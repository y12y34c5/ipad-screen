import UIKit
import SwiftUI
import AVFoundation

/// 把最新帧画到 CALayer.contents，按屏幕刷新节奏刷新；等比居中留黑边。
final class VideoCanvasView: UIView {
    private let store: FrameStore
    private let videoLayer = CALayer()
    private var displayLink: CADisplayLink?
    private var imageSize = CGSize.zero
    private var lastTouchPoint: (Float, Float)?

    var onTouch: ((Float, Float, Bool) -> Void)?

    init(store: FrameStore) {
        self.store = store
        super.init(frame: .zero)
        backgroundColor = .black
        isMultipleTouchEnabled = true

        videoLayer.contentsGravity = .resizeAspect
        videoLayer.backgroundColor = UIColor.black.cgColor
        videoLayer.magnificationFilter = .trilinear
        videoLayer.minificationFilter = .trilinear
        layer.addSublayer(videoLayer)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    deinit {
        displayLink?.invalidate()
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        videoLayer.frame = bounds
        CATransaction.commit()
    }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        if window == nil {
            stopDisplayLink()
        } else {
            startDisplayLink()
        }
    }

    private func startDisplayLink() {
        guard displayLink == nil else { return }
        let link = CADisplayLink(target: self, selector: #selector(tick))
        link.add(to: .main, forMode: .common)
        displayLink = link
    }

    private func stopDisplayLink() {
        displayLink?.invalidate()
        displayLink = nil
    }

    @objc private func tick() {
        guard let image = store.takeIfNew() else { return }

        CATransaction.begin()
        CATransaction.setDisableActions(true)
        videoLayer.contents = image
        videoLayer.contentsScale = traitCollection.displayScale
        CATransaction.commit()

        let size = CGSize(width: image.width, height: image.height)
        if size != imageSize {
            imageSize = size
            setNeedsLayout()
        }
    }

    // MARK: - 触摸 → 归一化坐标

    private func videoRect() -> CGRect {
        guard imageSize.width > 0, imageSize.height > 0 else { return .zero }
        return AVMakeRect(aspectRatio: imageSize, insideRect: bounds)
    }

    private func forward(_ touch: UITouch, down: Bool) {
        let rect = videoRect()
        guard rect.width > 0, rect.height > 0 else { return }

        let point = touch.location(in: self)
        // 点在黑边上时不要误触电脑画面
        if down && lastTouchPoint == nil && !rect.contains(point) {
            return
        }
        let nx = Float(min(max((point.x - rect.minX) / rect.width, 0), 1))
        let ny = Float(min(max((point.y - rect.minY) / rect.height, 0), 1))
        lastTouchPoint = (nx, ny)
        onTouch?(nx, ny, down)
    }

    override func touchesBegan(_ touches: Set<UITouch>, with event: UIEvent?) {
        guard let touch = touches.first else { return }
        forward(touch, down: true)
    }

    override func touchesMoved(_ touches: Set<UITouch>, with event: UIEvent?) {
        guard let touch = touches.first else { return }
        forward(touch, down: true)
    }

    override func touchesEnded(_ touches: Set<UITouch>, with event: UIEvent?) {
        guard let point = lastTouchPoint else { return }
        lastTouchPoint = nil
        onTouch?(point.0, point.1, false)
    }

    override func touchesCancelled(_ touches: Set<UITouch>, with event: UIEvent?) {
        guard let point = lastTouchPoint else { return }
        lastTouchPoint = nil
        onTouch?(point.0, point.1, false)
    }
}

struct VideoView: UIViewRepresentable {
    let store: FrameStore
    let onTouch: (Float, Float, Bool) -> Void

    func makeUIView(context: Context) -> VideoCanvasView {
        let view = VideoCanvasView(store: store)
        view.onTouch = onTouch
        return view
    }

    func updateUIView(_ uiView: VideoCanvasView, context: Context) {
        uiView.onTouch = onTouch
    }
}
