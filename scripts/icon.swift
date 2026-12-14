import AppKit

let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
for size in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let px = size * scale
        let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: px, pixelsHigh: px,
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
        let t = NSAffineTransform()
        t.scale(by: CGFloat(px) / 1024)
        t.concat()
        let tile = NSBezierPath(roundedRect: NSRect(x: 78, y: 78, width: 868, height: 868), xRadius: 198, yRadius: 198)
        NSGradient(starting: NSColor(srgbRed: 0.26, green: 0.34, blue: 0.67, alpha: 1),
                   ending: NSColor(srgbRed: 0.087, green: 0.116, blue: 0.24, alpha: 1))!.draw(in: tile, angle: -65)
        let font = NSFont.systemFont(ofSize: 630, weight: .semibold)
        let mark = NSAttributedString(string: "@", attributes: [.font: font, .foregroundColor: NSColor.white])
        let line = CTLineCreateWithAttributedString(mark)
        let bounds = CTLineGetBoundsWithOptions(line, .useGlyphPathBounds)
        let ctx = NSGraphicsContext.current!.cgContext
        ctx.textPosition = CGPoint(x: 512 - bounds.midX, y: 512 - bounds.midY)
        CTLineDraw(line, ctx)
        NSGraphicsContext.restoreGraphicsState()
        let suffix = scale == 1 ? "" : "@2x"
        try bitmap.representation(using: .png, properties: [:])!.write(to: folder.appendingPathComponent("icon_\(size)x\(size)\(suffix).png"))
    }
}
