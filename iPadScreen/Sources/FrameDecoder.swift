import Foundation
import ImageIO
import CoreGraphics

/// 后台解码，只处理最新一帧；解码期间到达的新帧会覆盖未解码的旧帧，不排队。
final class FrameDecoder {
    private let queue = DispatchQueue(label: "ss01.decode", qos: .userInitiated)
    private let lock = NSLock()
    private var latest: Data?
    private var decoding = false
    private let onImage: (CGImage) -> Void

    init(onImage: @escaping (CGImage) -> Void) {
        self.onImage = onImage
    }

    func submit(_ jpeg: Data) {
        lock.lock()
        latest = jpeg
        let shouldStart = !decoding
        if shouldStart {
            decoding = true
        }
        lock.unlock()

        if shouldStart {
            queue.async { [weak self] in
                self?.drain()
            }
        }
    }

    private func drain() {
        while true {
            lock.lock()
            guard let data = latest else {
                decoding = false
                lock.unlock()
                return
            }
            latest = nil
            lock.unlock()

            if let image = Self.decode(data) {
                onImage(image)
            }
        }
    }

    private static func decode(_ data: Data) -> CGImage? {
        guard let source = CGImageSourceCreateWithData(data as CFData, nil) else {
            return nil
        }
        let options: [CFString: Any] = [
            kCGImageSourceShouldCacheImmediately: true
        ]
        return CGImageSourceCreateImageAtIndex(source, 0, options as CFDictionary)
    }
}

/// 线程安全的最新帧存放处；渲染层按屏幕刷新率取用。
final class FrameStore {
    private let lock = NSLock()
    private var image: CGImage?
    private var generation: UInt64 = 0
    private var consumed: UInt64 = 0

    func put(_ image: CGImage) {
        lock.lock()
        self.image = image
        generation &+= 1
        lock.unlock()
    }

    func takeIfNew() -> CGImage? {
        lock.lock()
        defer { lock.unlock() }
        guard generation != consumed, let newest = image else {
            return nil
        }
        consumed = generation
        return newest
    }
}
