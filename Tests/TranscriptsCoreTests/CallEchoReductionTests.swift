#if os(macOS)
import AVFoundation
import Foundation
import Testing
@testable import TranscriptsCore

struct CallEchoReductionTests {
    private func write(_ url: URL, rate: Double, seconds: Double, channels: AVAudioChannelCount = 1,
                       signal: (Double, Int) -> Float) throws {
        let format = try #require(AVAudioFormat(standardFormatWithSampleRate: rate, channels: channels))
        let file = try AVAudioFile(forWriting: url, settings: format.settings)
        let frames = AVAudioFrameCount((rate * seconds).rounded())
        let pcm = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames))
        pcm.frameLength = frames
        for channel in 0..<Int(channels) {
            for i in 0..<Int(frames) { pcm.floatChannelData![channel][i] = signal(Double(i) / rate, channel) }
        }
        try file.write(from: pcm)
    }

    private func samples(_ url: URL) throws -> (AVAudioPCMBuffer, Double) {
        let file = try AVAudioFile(forReading: url)
        let pcm = try #require(AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length)))
        try file.read(into: pcm)
        return (pcm, file.processingFormat.sampleRate)
    }

    private func folder() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
        return url
    }

    @Test func archiveKeepsDirectBurstAndRemovesItsDelayedCopy() async throws {
        let dir = try folder()
        defer { try? FileManager.default.removeItem(at: dir) }
        let mic = dir.appendingPathComponent("mic.caf"), system = dir.appendingPathComponent("system.caf")
        func burst(_ t: Double) -> Float {
            (0..<0.045).contains(t) ? 0.5 * Float(sin(2 * .pi * 700 * t)) : 0
        }
        // The system starts 110 ms after the mic. A second burst tests that
        // the system-only tail survives after the mic file ends.
        try write(system, rate: 48_000, seconds: 1) { t, _ in burst(t - 0.14) + burst(t - 0.85) }
        try write(mic, rate: 44_100, seconds: 0.75) { t, _ in 0.5 * burst(t - 0.37) }
        let result = await AudioMixer.mixCall(microphone: mic, system: system, systemOffset: 0.11,
                                              into: dir.appendingPathComponent("mixed.m4a"))
        let (pcm, rate) = try samples(try #require(result))
        let data = pcm.floatChannelData![0]
        func rms(_ start: Double) -> Double {
            let frames = Int(start * rate)..<Int((start + 0.030) * rate)
            return sqrt(frames.reduce(0.0) { $0 + pow(Double(data[$1]), 2) } / Double(frames.count))
        }
        try #require(Double(pcm.frameLength) / rate > 1.05)
        #expect(rms(0.15) < 0.01)
        #expect(rms(0.255) > 0.20)
        #expect(rms(0.375) < 0.012)
        #expect(rms(0.965) > 0.20)
    }

    @Test func overlappingLocalVoiceSurvivesWithAnInvertedEcho() throws {
        let dir = try folder()
        defer { try? FileManager.default.removeItem(at: dir) }
        let mic = dir.appendingPathComponent("mic.caf"), system = dir.appendingPathComponent("system.caf")
        let output = dir.appendingPathComponent("cleaned.caf")
        func remote(_ t: Double) -> Float {
            guard t >= 0 else { return 0 }
            return Float(0.3 * sin(2 * .pi * (330 * t + 200 * t * t))
                         + 0.14 * sin(2 * .pi * (900 * t + 135 * t * t)))
        }
        func local(_ t: Double, _ channel: Int) -> Float {
            guard t > 0.45 else { return 0 }
            return Float(0.32 * sin(2 * .pi * (740 * t + 52 * t * t) + Double(channel)))
        }
        let rate = 48_000.0
        try write(system, rate: rate, seconds: 1.4) { t, _ in remote(t) }
        try write(mic, rate: rate, seconds: 1.3, channels: 2) { t, ch in
            local(t, ch) - Float(ch == 0 ? 0.55 : 0.36) * remote(t - 0.1193)
        }
        #expect(try CallEchoReduction.clean(microphone: mic, system: system, systemOffset: 0, into: output))
        let (pcm, _) = try samples(output)
        for channel in 0..<2 {
            // Compare with the known clean local signal, including during
            // double talk. Muting the microphone would fail this comparison.
            let data = pcm.floatChannelData![channel]
            var error = 0.0, originalEcho = 0.0
            for i in 12_000..<Int(pcm.frameLength) {
                let t = Double(i) / rate
                error += pow(Double(data[i] - local(t, channel)), 2)
                originalEcho += pow(Double(channel == 0 ? 0.55 : 0.36) * Double(remote(t - 0.1193)), 2)
            }
            #expect(error < originalEcho * 0.08)
        }
    }

    @Test func followsAChangedDelayAndAnEarlyRoomReflection() throws {
        let dir = try folder()
        defer { try? FileManager.default.removeItem(at: dir) }
        let mic = dir.appendingPathComponent("mic.caf"), system = dir.appendingPathComponent("system.caf")
        let rate = 24_000.0
        var seed: UInt32 = 42
        var sample: Float = 0
        let remote = (0..<48_000).map { _ -> Float in
            seed = 1_664_525 &* seed &+ 1_013_904_223
            sample = 0.75 * sample + 0.2 * (Float(seed) / Float(UInt32.max) - 0.5)
            return sample
        }
        try write(system, rate: rate, seconds: 2) { t, _ in remote[Int((t * rate).rounded())] }
        try write(mic, rate: rate, seconds: 2) { t, _ in
            let direct = Int((t * rate).rounded()) - (t < 1 ? 2_880 : 3_600)
            let reflection = direct - 168
            return (direct >= 0 ? 0.5 * remote[direct] : 0)
                + (reflection >= 0 ? 0.2 * remote[reflection] : 0)
        }
        let output = dir.appendingPathComponent("cleaned.caf")
        #expect(try CallEchoReduction.clean(microphone: mic, system: system, systemOffset: 0, into: output))
        let (original, _) = try samples(mic)
        let (cleaned, _) = try samples(output)
        try #require(cleaned.frameLength == original.frameLength)
        for start in [12_000, 36_000] {
            let window = start..<(start + 8_000)
            func energy(_ pcm: AVAudioPCMBuffer) -> Double {
                window.reduce(0) { $0 + pow(Double(pcm.floatChannelData![0][$1]), 2) }
            }
            #expect(energy(cleaned) < 0.05 * energy(original))
        }
    }

    @Test func independentChannelsPassThroughWithoutCorrection() throws {
        let dir = try folder()
        defer { try? FileManager.default.removeItem(at: dir) }
        let mic = dir.appendingPathComponent("mic.caf"), system = dir.appendingPathComponent("system.caf")
        try write(mic, rate: 48_000, seconds: 0.8) { t, _ in Float(0.3 * sin(2 * .pi * 440 * t)) }
        try write(system, rate: 48_000, seconds: 0.8) { t, _ in Float(0.3 * sin(2 * .pi * 992 * t)) }
        #expect(try !CallEchoReduction.clean(microphone: mic, system: system, systemOffset: 0,
                                             into: dir.appendingPathComponent("mic-copy.caf")))
    }
}
#endif
