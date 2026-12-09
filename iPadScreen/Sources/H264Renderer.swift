import AVFoundation
import CoreMedia
import UIKit
import VideoToolbox

/// 接收服务端发来的 H.264 NAL（每包：4B 总长 + 4B NAL 长 + NAL），
/// 交给 AVSampleBufferDisplayLayer 用 VideoToolbox 硬解并直接显示。
final class H264Renderer {
    let layer = AVSampleBufferDisplayLayer()

    private let lock = NSLock()
    private var sps: Data?
    private var pps: Data?
    private var format: CMVideoFormatDescription?
    private var waiting: [Data] = []
    private(set) var videoSize: CGSize = .zero

    init() {
        layer.videoGravity = .resizeAspect
        layer.backgroundColor = UIColor.black.cgColor
    }

    func reset() {
        lock.lock()
        sps = nil
        pps = nil
        format = nil
        waiting.removeAll()
        videoSize = .zero
        lock.unlock()
        DispatchQueue.main.async { [weak self] in
            self?.layer.flush()
        }
    }

    func push(_ nal: Data) {
        guard let first = nal.first else { return }
        let nalType = first & 0x1F

        lock.lock()
        defer { lock.unlock() }

        switch nalType {
        case 7:
            sps = nal
            tryBuildFormatLocked()
        case 8:
            pps = nal
            tryBuildFormatLocked()
        case 1, 5:
            guard let fmt = format else {
                waiting.append(nal)
                if waiting.count > 90 { waiting.removeFirst() }
                return
            }
            enqueueLocked(nal: nal, format: fmt)
        default:
            break
        }
    }

    private func tryBuildFormatLocked() {
        guard format == nil, let sps = sps, let pps = pps else { return }
        var desc: CMVideoFormatDescription?
        let status: OSStatus = sps.withUnsafeBytes { spsRaw in
            pps.withUnsafeBytes { ppsRaw in
                var pointers: [UnsafePointer<UInt8>] = [
                    spsRaw.bindMemory(to: UInt8.self).baseAddress!,
                    ppsRaw.bindMemory(to: UInt8.self).baseAddress!,
                ]
                var sizes: [Int] = [sps.count, pps.count]
                return CMVideoFormatDescriptionCreateFromH264ParameterSets(
                    allocator: kCFAllocatorDefault,
                    parameterSetCount: 2,
                    parameterSetPointers: &pointers,
                    parameterSetSizes: &sizes,
                    nalUnitHeaderLength: 4,
                    formatDescriptionOut: &desc
                )
            }
        }
        guard status == noErr, let fmt = desc else { return }
        format = fmt
        let dims = CMVideoFormatDescriptionGetDimensions(fmt)
        videoSize = CGSize(width: Int(dims.width), height: Int(dims.height))

        let pending = waiting
        waiting.removeAll()
        for nal in pending {
            enqueueLocked(nal: nal, format: fmt)
        }
    }

    private func enqueueLocked(nal: Data, format: CMVideoFormatDescription) {
        var avcc = Data(capacity: 4 + nal.count)
        var length = UInt32(nal.count).bigEndian
        withUnsafeBytes(of: &length) { avcc.append(contentsOf: $0) }
        avcc.append(nal)

        var blockBuffer: CMBlockBuffer?
        let size = avcc.count
        guard CMBlockBufferCreateWithMemoryBlock(
            allocator: kCFAllocatorDefault,
            memoryBlock: nil,
            blockLength: size,
            blockAllocator: kCFAllocatorDefault,
            customBlockSource: nil,
            offsetToData: 0,
            dataLength: size,
            flags: 0,
            blockBufferOut: &blockBuffer
        ) == kCMBlockBufferNoErr, let bb = blockBuffer else { return }

        let copied = avcc.withUnsafeBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return false }
            return CMBlockBufferReplaceDataBytes(
                with: base,
                blockBuffer: bb,
                offsetIntoDestination: 0,
                dataLength: size
            ) == kCMBlockBufferNoErr
        }
        guard copied else { return }

        var timing = CMSampleTimingInfo(
            duration: CMTime(value: 1, timescale: 1000),
            presentationTimeStamp: CMClockGetTime(CMClockGetHostTimeClock()),
            decodeTimeStamp: .invalid
        )
        var sampleSize = size
        var sample: CMSampleBuffer?
        let created = CMSampleBufferCreateReady(
            allocator: kCFAllocatorDefault,
            dataBuffer: bb,
            formatDescription: format,
            sampleCount: 1,
            sampleTimingEntryCount: 1,
            sampleTimingArray: &timing,
            sampleSizeEntryCount: 1,
            sampleSizeArray: &sampleSize,
            sampleBufferOut: &sample
        )
        guard created == noErr, let sb = sample else { return }

        if let attachments = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: true) {
            let count = CFArrayGetCount(attachments)
            if count > 0 {
                let dict = unsafeBitCast(
                    CFArrayGetValueAtIndex(attachments, 0),
                    to: CFMutableDictionary.self
                )
                CFDictionarySetValue(
                    dict,
                    Unmanaged.passUnretained(kCMSampleAttachmentKey_DisplayImmediately).toOpaque(),
                    Unmanaged.passUnretained(kCFBooleanTrue).toOpaque()
                )
            }
        }

        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            if self.layer.status == .failed {
                self.layer.flush()
            }
            self.layer.enqueue(sb)
        }
    }
}
