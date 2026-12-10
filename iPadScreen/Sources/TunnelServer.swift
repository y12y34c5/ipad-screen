import Foundation
import Combine
import Network
import CoreGraphics
import UIKit

/// 监听 127.0.0.1:9000，接收 "SS01" 握手 + 每帧 4 字节大端长度 + JPEG。
/// 所有网络回调都在 netQueue 上执行，UI 状态通过主线程发布。
final class TunnelServer: ObservableObject {
    static let listenPort: UInt16 = 9000

    @Published private(set) var isConnected = false
    @Published private(set) var statusText = "正在启动…"
    @Published private(set) var totalBytes: UInt64 = 0
    @Published private(set) var frameCount: UInt64 = 0
    @Published private(set) var fps: Double = 0
    @Published private(set) var resolutionText = "-"
    @Published private(set) var isH264 = false

    let frameStore = FrameStore()
    let h264Renderer = H264Renderer()

    private let netQueue = DispatchQueue(label: "ss01.network")
    private var listener: NWListener?
    private var connection: NWConnection?
    private var connectionID: UInt64 = 0
    private var parser = FrameParser()
    private var relistenWork: DispatchWorkItem?
    private var statsTimer: DispatchSourceTimer?
    private var statusTimer: DispatchSourceTimer?

    // 仅 netQueue 访问
    private var rxBytes: UInt64 = 0
    private var decodedFrames: UInt64 = 0
    private var lastImageSize = CGSize.zero
    private var lastSampleAt = Date()
    private var lastSampleFrames: UInt64 = 0
    private var connectedInternal = false

    private lazy var decoder: FrameDecoder = {
        FrameDecoder { [weak self] image in
            guard let self = self else { return }
            self.frameStore.put(image)
            self.netQueue.async {
                self.decodedFrames &+= 1
                self.lastImageSize = CGSize(width: image.width, height: image.height)
            }
        }
    }()

    deinit {
        statsTimer?.cancel()
        listener?.cancel()
        connection?.cancel()
    }

    // MARK: - 生命周期

    func start() {
        netQueue.async { [weak self] in
            guard let self = self else { return }
            if self.listener == nil {
                self.startListening()
            }
        }
        startStatsTimer()
    }

    func stop() {
        netQueue.async { [weak self] in
            guard let self = self else { return }
            self.relistenWork?.cancel()
            self.relistenWork = nil
            self.connectionID &+= 1
            self.connection?.cancel()
            self.connection = nil
            self.listener?.cancel()
            self.listener = nil
            self.stopStatusTimer()
            self.connectedInternal = false
        }
    }

    /// 从后台回到前台后，旧监听/连接可能已失效，强制重建。
    func restartAfterForeground() {
        netQueue.async { [weak self] in
            guard let self = self else { return }
            self.relistenWork?.cancel()
            self.relistenWork = nil
            self.connectionID &+= 1
            self.connection?.cancel()
            self.connection = nil
            self.listener?.cancel()
            self.listener = nil
            self.stopStatusTimer()
            self.parser.reset()
            self.connectedInternal = false
            self.netQueue.asyncAfter(deadline: .now() + 0.3) { [weak self] in
                guard let self = self else { return }
                if self.listener == nil {
                    self.startListening()
                }
            }
        }
        startStatsTimer()
    }

    // MARK: - 监听

    private func startListening() {
        guard let port = NWEndpoint.Port(rawValue: Self.listenPort) else { return }
        let params = NWParameters.tcp
        params.allowLocalEndpointReuse = true
        // 注意：不能同时设置 requiredLocalEndpoint 和 on:，否则 iOS 17+ 会报 NWError 22

        do {
            let newListener = try NWListener(using: params, on: port)
            listener = newListener

            newListener.stateUpdateHandler = { [weak self, weak newListener] state in
                guard let self = self, let newListener = newListener else { return }
                guard self.listener === newListener else { return }
                switch state {
                case .ready:
                    self.publish(status: "等待电脑连接 · 127.0.0.1:\(Self.listenPort)")
                case .failed(let error):
                    self.publish(status: "监听失败：\(Self.describe(error))")
                    self.listener?.cancel()
                    self.listener = nil
                    self.scheduleRelisten()
                case .cancelled:
                    self.listener = nil
                default:
                    break
                }
            }

            newListener.newConnectionHandler = { [weak self, weak newListener] conn in
                guard let self = self, let newListener = newListener else {
                    conn.cancel()
                    return
                }
                guard self.listener === newListener else {
                    conn.cancel()
                    return
                }
                self.accept(conn)
            }

            newListener.start(queue: netQueue)
        } catch {
            publish(status: "监听启动失败：\(Self.describe(error))")
            scheduleRelisten()
        }
    }

    /// 把英文 NWError / POSIX 错误转成中文提示，避免界面出现整句英文
    static func describe(_ error: Error) -> String {
        if let nw = error as? NWError {
            switch nw {
            case .posix(let code):
                switch code {
                case .EADDRINUSE:
                    return "端口 \(listenPort) 已被占用，请彻底关闭本 App 后重新打开（必要时重启 iPad）"
                case .EACCES:
                    return "没有权限监听该端口"
                case .ECONNREFUSED:
                    return "电脑拒绝了连接，请确认电脑端已启动推流"
                case .ECONNRESET:
                    return "连接被重置，通常是电脑端断开或数据线松动"
                case .ETIMEDOUT:
                    return "连接超时，请检查数据线是否支持数据传输"
                case .ENETUNREACH, .EHOSTUNREACH:
                    return "网络不可达，请确认设备已通过 USB 连接电脑"
                case .EPIPE:
                    return "连接已断开"
                default:
                    return "网络错误（\(code.rawValue)）"
                }
            case .dns(let type):
                return "域名解析失败（\(type))"
            case .tls(let status):
                return "加密连接失败（\(status)）"
            @unknown default:
                return "未知网络错误"
            }
        }
        return "未知错误"
    }

    private func scheduleRelisten() {
        relistenWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            if self.listener == nil {
                self.startListening()
            }
        }
        relistenWork = work
        netQueue.asyncAfter(deadline: .now() + 1.0, execute: work)
    }

    // MARK: - 连接

    private func accept(_ conn: NWConnection) {
        connection?.cancel()
        connection = conn
        parser.reset()
        h264Renderer.reset()
        DispatchQueue.main.async { self.isH264 = false }
        rxBytes = 0
        connectionID &+= 1
        let myID = connectionID

        conn.stateUpdateHandler = { [weak self, weak conn] state in
            guard let self = self, let conn = conn else { return }
            guard self.connectionID == myID else { return }
            switch state {
            case .ready:
                self.connectedInternal = true
                self.publishConnected(true)
                self.publish(status: "已连接 · 正在接收画面")
            case .failed(let error):
                self.drop(conn, reason: Self.describe(error), id: myID)
            case .cancelled:
                self.drop(conn, reason: "连接已取消", id: myID)
            default:
                break
            }
        }

        conn.start(queue: netQueue)
        receive(on: conn, id: myID)
        startStatusTimer(for: conn, id: myID)
        publishCounters()
    }

    private func drop(_ conn: NWConnection, reason: String, id: UInt64) {
        guard connectionID == id else { return }
        conn.cancel()
        connection = nil
        connectionID &+= 1
        parser.reset()
        stopStatusTimer()
        connectedInternal = false
        publishConnected(false)
        publish(status: "连接断开（\(reason)），等待电脑重连…")
        // 把最后的计数刷到界面，阶段一断开后也能看到准确的字节数
        publishCounters()
    }

    private func publishCounters() {
        let bytes = rxBytes
        let frames = decodedFrames
        let size = lastImageSize
        let connected = connectedInternal
        DispatchQueue.main.async {
            self.totalBytes = bytes
            self.frameCount = frames
            self.resolutionText = size.width > 0
                ? "\(Int(size.width))×\(Int(size.height))"
                : "-"
            self.isConnected = connected
        }
    }

    private func receive(on conn: NWConnection, id: UInt64) {
        conn.receive(minimumIncompleteLength: 1, maximumLength: 256 * 1024) {
            [weak self] data, _, isComplete, error in
            guard let self = self else { return }
            guard self.connectionID == id else { return }

            if let data = data, !data.isEmpty {
                self.rxBytes &+= UInt64(data.count)
                let frames = self.parser.feed(data)
                if self.parser.isH264 {
                    if !self.isH264 {
                        DispatchQueue.main.async { self.isH264 = true }
                    }
                    for nal in frames {
                        self.h264Renderer.push(nal)
                        self.decodedFrames &+= 1
                    }
                    let size = self.h264Renderer.videoSize
                    if size.width > 0 {
                        self.lastImageSize = size
                    }
                } else {
                    for jpeg in frames {
                        self.decoder.submit(jpeg)
                    }
                }
            }

            if let error = error {
                self.drop(conn, reason: Self.describe(error), id: id)
                return
            }
            if isComplete {
                self.drop(conn, reason: "对端关闭", id: id)
                return
            }
            self.receive(on: conn, id: id)
        }
    }

    // MARK: - 状态回传（供 Windows 确认数据真的送达）

    private func startStatusTimer(for conn: NWConnection, id: UInt64) {
        statusTimer?.cancel()
        sendStatus(on: conn)
        let timer = DispatchSource.makeTimerSource(queue: netQueue)
        timer.schedule(deadline: .now() + 0.5, repeating: 0.5)
        timer.setEventHandler { [weak self, weak conn] in
            guard let self = self, let conn = conn else { return }
            guard self.connectionID == id else { return }
            self.sendStatus(on: conn)
        }
        timer.resume()
        statusTimer = timer
    }

    private func sendStatus(on conn: NWConnection) {
        let data = StatusPacket(bytes: rxBytes).encoded
        conn.send(content: data, completion: .contentProcessed { _ in })
    }

    private func stopStatusTimer() {
        statusTimer?.cancel()
        statusTimer = nil
    }

    // MARK: - 触控回传

    func sendTouch(x: Float, y: Float, down: Bool) {
        let data = TouchPacket(x: x, y: y, down: down).encoded
        netQueue.async { [weak self] in
            guard let self = self, let conn = self.connection else { return }
            conn.send(content: data, completion: .contentProcessed { _ in })
        }
    }

    // MARK: - 统计

    private func startStatsTimer() {
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            guard self.statsTimer == nil else { return }
            let timer = DispatchSource.makeTimerSource(queue: .main)
            timer.schedule(deadline: .now() + 0.5, repeating: 0.5)
            timer.setEventHandler { [weak self] in
                self?.refreshStats()
            }
            timer.resume()
            self.statsTimer = timer
        }
    }

    private func refreshStats() {
        netQueue.async { [weak self] in
            guard let self = self else { return }
            let now = Date()
            let elapsed = now.timeIntervalSince(self.lastSampleAt)
            guard elapsed >= 0.4 else { return }

            let framesDelta = self.decodedFrames &- self.lastSampleFrames
            let currentFPS = Double(framesDelta) / elapsed
            self.lastSampleFrames = self.decodedFrames
            self.lastSampleAt = now

            let bytes = self.rxBytes
            let frames = self.decodedFrames
            let connected = self.connectedInternal
            let size = self.lastImageSize

            DispatchQueue.main.async {
                self.totalBytes = bytes
                self.frameCount = frames
                self.fps = currentFPS
                self.resolutionText = size.width > 0
                    ? "\(Int(size.width))×\(Int(size.height))"
                    : "-"
                self.isConnected = connected
            }
        }
    }

    private func publish(status: String) {
        DispatchQueue.main.async {
            self.statusText = status
        }
    }

    private func publishConnected(_ value: Bool) {
        connectedInternal = value
        DispatchQueue.main.async {
            self.isConnected = value
        }
    }
}

// MARK: - 协议解析

/// 扫描 "SS01"（JPEG）或 "SS02"（H.264）握手；之后读 4 字节大端长度 + 载荷。
/// H.264 载荷内部是 4 字节 NAL 长度 + NAL。
final class FrameParser {
    static let magicJPEG: [UInt8] = Array("SS01".utf8)
    static let magicH264: [UInt8] = Array("SS02".utf8)
    static let maxFrameLength: UInt32 = 20 * 1024 * 1024

    private(set) var isH264 = false
    private var scanning: [UInt8] = []
    private var framing = false
    private var buffer: [UInt8] = []
    private var magic: [UInt8] = magicJPEG

    func reset() {
        scanning.removeAll(keepingCapacity: true)
        buffer.removeAll(keepingCapacity: true)
        framing = false
        isH264 = false
        magic = Self.magicJPEG
    }

    func feed(_ data: Data) -> [Data] {
        var frames: [Data] = []
        let incoming = [UInt8](data)

        if !framing {
            scanning.append(contentsOf: incoming)
            guard let found = Self.findMagic(in: scanning) else {
                if scanning.count > 3 {
                    scanning.removeFirst(scanning.count - 3)
                }
                return frames
            }
            isH264 = found.h264
            magic = found.h264 ? Self.magicH264 : Self.magicJPEG
            framing = true
            let rest = scanning[(found.offset + magic.count)...]
            buffer.append(contentsOf: rest)
            scanning.removeAll(keepingCapacity: true)
        } else {
            buffer.append(contentsOf: incoming)
        }

        while buffer.count >= 4 {
            let length = (UInt32(buffer[0]) << 24)
                | (UInt32(buffer[1]) << 16)
                | (UInt32(buffer[2]) << 8)
                | UInt32(buffer[3])

            if length == 0 || length > Self.maxFrameLength {
                // 数据错位：丢掉旧数据，回到扫描态重新找握手
                let remainder = buffer
                reset()
                if let found = Self.findMagic(in: remainder) {
                    isH264 = found.h264
                    magic = found.h264 ? Self.magicH264 : Self.magicJPEG
                    framing = true
                    buffer = Array(remainder[(found.offset + magic.count)...])
                }
                return frames
            }

            let total = 4 + Int(length)
            if buffer.count < total { break }

            var payload = Array(buffer[4..<total])
            buffer.removeFirst(total)
            if isH264 {
                if payload.count >= 4 {
                    let nalLength = (UInt32(payload[0]) << 24)
                        | (UInt32(payload[1]) << 16)
                        | (UInt32(payload[2]) << 8)
                        | UInt32(payload[3])
                    if Int(nalLength) <= payload.count - 4 {
                        let nal = Array(payload[4..<(4 + Int(nalLength))])
                        frames.append(Data(nal))
                    }
                }
            } else {
                frames.append(Data(payload))
            }
        }
        return frames
    }

    private static func findMagic(in bytes: [UInt8]) -> (offset: Int, h264: Bool)? {
        guard bytes.count >= 4 else { return nil }
        let last = bytes.count - 4
        var index = 0
        while index <= last {
            if bytes[index] == 0x53, bytes[index + 1] == 0x53 {  // "SS"
                if bytes[index + 2] == 0x30, bytes[index + 3] == 0x31 {  // "01"
                    return (index, false)
                }
                if bytes[index + 2] == 0x30, bytes[index + 3] == 0x32 {  // "02"
                    return (index, true)
                }
            }
            index += 1
        }
        return nil
    }
}

// MARK: - 触控包

struct TouchPacket {
    let x: Float
    let y: Float
    let down: Bool

    /// 1 字节类型 + 2 个 little-endian float32 + 1 字节按键 = 10 字节
    var encoded: Data {
        var bytes: [UInt8] = []
        bytes.reserveCapacity(10)
        bytes.append(1)
        var fx = x.bitPattern.littleEndian
        withUnsafeBytes(of: &fx) { bytes.append(contentsOf: $0) }
        var fy = y.bitPattern.littleEndian
        withUnsafeBytes(of: &fy) { bytes.append(contentsOf: $0) }
        bytes.append(down ? 1 : 0)
        return Data(bytes)
    }
}

struct StatusPacket {
    let bytes: UInt64

    /// 1 字节类型 + 8 字节 little-endian 已收字节数 + 1 字节保留 = 10 字节
    var encoded: Data {
        var data = Data()
        data.reserveCapacity(10)
        data.append(2)
        var value = bytes.littleEndian
        withUnsafeBytes(of: &value) { data.append(contentsOf: $0) }
        data.append(0)
        return data
    }
}
