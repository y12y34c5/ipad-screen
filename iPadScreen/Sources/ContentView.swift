import SwiftUI
import UIKit

struct ContentView: View {
    @StateObject private var server = TunnelServer()
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        ZStack(alignment: .topLeading) {
            Color.black.ignoresSafeArea()

            Group {
                if server.isH264 {
                    H264VideoView(renderer: server.h264Renderer) { x, y, down in
                        server.sendTouch(x: x, y: y, down: down)
                    }
                } else {
                    VideoView(store: server.frameStore) { x, y, down in
                        server.sendTouch(x: x, y: y, down: down)
                    }
                }
            }
            .ignoresSafeArea()

            HUDView(server: server)
                .padding(12)
        }
        .statusBar(hidden: true)
        .onAppear {
            UIApplication.shared.isIdleTimerDisabled = true
            server.start()
        }
        .onChange(of: scenePhase) { phase in
            if phase == .active {
                UIApplication.shared.isIdleTimerDisabled = true
                // 从后台回来时 socket 往往已经被系统掐断，重建监听
                server.restartAfterForeground()
            }
        }
    }
}

struct HUDView: View {
    @ObservedObject var server: TunnelServer

    private var bytesText: String {
        ByteCountFormatter.string(fromByteCount: Int64(server.totalBytes), countStyle: .binary)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Circle()
                    .fill(server.isConnected ? Color.green : Color.orange)
                    .frame(width: 8, height: 8)
                Text(server.statusText)
                    .font(.system(size: 12, weight: .semibold))
            }
            Text("字节计数 \(server.totalBytes) B（\(bytesText)）")
                .font(.system(size: 12, design: .monospaced))
            Text("解码 \(server.frameCount) 帧 · \(String(format: "%.1f", server.fps)) fps · \(server.resolutionText)")
                .font(.system(size: 12, design: .monospaced))
        }
        .foregroundColor(.white)
        .padding(.horizontal, 10)
        .padding(.vertical, 8)
        .background(Color.black.opacity(0.55))
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .allowsHitTesting(false)
    }
}
