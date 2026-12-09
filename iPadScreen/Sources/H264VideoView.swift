import UIKit
import SwiftUI
import AVFoundation

/// H.264 显示视图：宿主 AVSampleBufferDisplayLayer，并转发触摸。
final class H264CanvasView: UIView {
    private let renderer: H264Renderer
    private var aspectSize = CGSize.zero
    private var lastTouchPoint: (Float, Float)?
    private var sizePoll: CADisplayLink?

    var onTouch: ((Float, Float, Bool) -> Void)?

    init(renderer: H264Renderer) {
        self.renderer = renderer
        super.init(frame: .zero)
        backgroundColor = .black
        isMultipleTouchEnabled = true
        layer.addSublayer(renderer.layer)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    deinit {
        sizePoll?.invalidate()
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        renderer.layer.frame = bounds
        CATransaction.commit()
    }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        if window == nil {
            sizePoll?.invalidate()
            sizePoll = nil
        } else if sizePoll == nil {
            let link = CADisplayLink(target: self, selector: #selector(pollSize))
            link.add(to: .main, forMode: .common)
            sizePoll = link
        }
    }

    @objc private func pollSize() {
        let size = renderer.videoSize
        if size != aspectSize, size.width > 0 {
            aspectSize = size
        }
    }

    private func videoRect() -> CGRect {
        guard aspectSize.width > 0, aspectSize.height > 0 else { return .zero }
        return AVMakeRect(aspectRatio: aspectSize, insideRect: bounds)
    }

    private func forward(_ touch: UITouch, down: Bool) {
        let rect = videoRect()
        guard rect.width > 0, rect.height > 0 else { return }
        let point = touch.location(in: self)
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

struct H264VideoView: UIViewRepresentable {
    let renderer: H264Renderer
    let onTouch: (Float, Float, Bool) -> Void

    func makeUIView(context: Context) -> H264CanvasView {
        let view = H264CanvasView(renderer: renderer)
        view.onTouch = onTouch
        return view
    }

    func updateUIView(_ uiView: H264CanvasView, context: Context) {
        uiView.onTouch = onTouch
    }
}
