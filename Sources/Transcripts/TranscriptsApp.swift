import SwiftUI

/// A pocket recorder, complete in itself: it captures clean audio, transcribes
/// it live on-device, and keeps a browsable library. No diarization, no LLM —
/// deliberately. Each recording is also described by a `DeviceCapture` sidecar
/// and dropped into a folder a companion Mac can watch, so heavier processing
/// (speaker names, summaries) can happen there when one exists.
@main
struct TranscriptsApp: App {
    @StateObject private var model = RecorderModel.shared

    var body: some Scene {
        WindowGroup {
            rootView
                .environmentObject(model)
                // Audio shared or opened from another app — a call recording
                // exported from Notes, a Voice Memo, a file from Files.
                .onOpenURL { url in
                    Task { await model.importAudio(from: url) }
                }
        }
    }

    @ViewBuilder
    private var rootView: some View {
        #if compiler(>=6.4)
        if #available(iOS 27.1, *), UIDevice.current.userInterfaceIdiom == .phone {
            ContentView().toolbarVerticalBehavior(.disabled)
        } else {
            ContentView()
        }
        #else
        ContentView()
        #endif
    }
}
