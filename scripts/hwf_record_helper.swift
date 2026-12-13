import AppKit
import AVFoundation
import ScreenCaptureKit

struct FrameEntry: Decodable { let path: String, ms: Int64 }
let fm = FileManager.default

func jsonOut(_ d: [String: Any]) {
  guard let b = try? JSONSerialization.data(withJSONObject: d, options: [.sortedKeys]),
        let t = String(data: b, encoding: .utf8) else { return }
  print(t)
  fflush(stdout)
}

func fail(_ stage: String, _ msg: String) -> Never {
  jsonOut(["ok": false, "stage": stage, "error": msg])
  Foundation.exit(1)
}

func arg(_ a: [String], _ f: String) -> String? { a.firstIndex(of: f).flatMap { $0 + 1 < a.count ? a[$0 + 1] : nil } }
func intArg(_ a: [String], _ f: String, _ d: Int) -> Int { arg(a, f).flatMap(Int.init) ?? d }
func parsePids(_ a: [String]) -> Set<Int32> {
  Set((arg(a, "--pids") ?? "").split(separator: ",").compactMap { Int32($0.trimmingCharacters(in: .whitespaces)) })
}
func fileSize(_ p: String) -> Int { (try? fm.attributesOfItem(atPath: p)[.size] as? Int) ?? 0 }
func wrErr(_ w: AVAssetWriter, _ fb: String) -> String { w.error?.localizedDescription ?? fb }
func sleepMs(_ ms: UInt64) async { try? await Task.sleep(nanoseconds: ms * 1_000_000) }
func scaledDims(_ w: Double, _ h: Double, _ maxW: Int) -> (Int, Int) {
  let s = min(1.0, Double(max(320, maxW)) / max(1.0, w))
  return (max(2, Int((w * s).rounded())) & ~1, max(2, Int((h * s).rounded())) & ~1)
}

func makeWriter(_ out: String, _ w: Int, _ h: Int, _ br: Int, _ kf: Int, _ rt: Bool) -> (
  AVAssetWriter, AVAssetWriterInput, AVAssetWriterInputPixelBufferAdaptor
) {
  let url = URL(fileURLWithPath: out)
  try? fm.removeItem(at: url)
  try? fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
  guard let wr = try? AVAssetWriter(outputURL: url, fileType: .mp4) else { fail("writer-init", "init failed") }
  wr.shouldOptimizeForNetworkUse = true
  let comp: [String: Any] = [
    AVVideoAverageBitRateKey: br, AVVideoMaxKeyFrameIntervalKey: max(8, kf),
    AVVideoProfileLevelKey: AVVideoProfileLevelH264MainAutoLevel, AVVideoAllowFrameReorderingKey: false]
  let inp = AVAssetWriterInput(mediaType: .video, outputSettings: [
    AVVideoCodecKey: AVVideoCodecType.h264, AVVideoWidthKey: w, AVVideoHeightKey: h, AVVideoCompressionPropertiesKey: comp])
  inp.expectsMediaDataInRealTime = rt
  let adp = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: inp, sourcePixelBufferAttributes: [
    kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA),
    kCVPixelBufferWidthKey as String: w, kCVPixelBufferHeightKey as String: h])
  guard wr.canAdd(inp) else { fail("writer-input", "add input failed") }
  wr.add(inp)
  return (wr, inp, adp)
}

func finishWriter(_ wr: AVAssetWriter, _ inp: AVAssetWriterInput) async {
  inp.markAsFinished()
  await wr.finishWriting()
  if wr.status != .completed { fail("writer-finish", wrErr(wr, "finish failed")) }
}

func listWindows(_ args: [String]) {
  let pids = parsePids(args), appF = arg(args, "--app")?.lowercased() ?? ""
  let raw = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], 0) as? [[String: Any]] ?? []
  let items: [[String: Any]] = raw.compactMap { i in
    guard i[kCGWindowLayer as String] as? Int == 0, let wid = i[kCGWindowNumber as String] as? UInt32,
          let pid = i[kCGWindowOwnerPID as String] as? Int32,
          let b = i[kCGWindowBounds as String] as? [String: Double],
          let w = b["Width"], let h = b["Height"], w >= 200, h >= 150,
          (i[kCGWindowAlpha as String] as? Double ?? 1) > 0.01 else { return nil }
    let own = i[kCGWindowOwnerName as String] as? String ?? "", ttl = i[kCGWindowName as String] as? String ?? ""
    guard (pids.isEmpty || pids.contains(pid))
            && (appF.isEmpty || "\(own) \(ttl)".lowercased().contains(appF)) else { return nil }
    return ["window_id": Int(wid), "pid": Int(pid), "app": own, "title": ttl,
            "x": Int(b["X"] ?? 0), "y": Int(b["Y"] ?? 0), "width": Int(w), "height": Int(h)]
  }
  jsonOut(["ok": true, "screen_capture_access": CGPreflightScreenCaptureAccess(), "windows": items])
}

func copyBGRA(_ src: CVPixelBuffer) -> CVPixelBuffer? {
  let w = CVPixelBufferGetWidth(src), h = CVPixelBufferGetHeight(src)
  var dst: CVPixelBuffer?
  let a = [kCVPixelBufferCGImageCompatibilityKey: true, kCVPixelBufferCGBitmapContextCompatibilityKey: true,
           kCVPixelBufferIOSurfacePropertiesKey: [:] as [CFString: Any]] as CFDictionary
  guard CVPixelBufferCreate(nil, w, h, CVPixelBufferGetPixelFormatType(src), a, &dst) == 0,
        let out = dst else { return nil }
  CVPixelBufferLockBaseAddress(src, .readOnly)
  CVPixelBufferLockBaseAddress(out, [])
  defer {
    CVPixelBufferUnlockBaseAddress(out, [])
    CVPixelBufferUnlockBaseAddress(src, .readOnly)
  }
  guard let sb = CVPixelBufferGetBaseAddress(src), let db = CVPixelBufferGetBaseAddress(out) else { return nil }
  let sr = CVPixelBufferGetBytesPerRow(src), dr = CVPixelBufferGetBytesPerRow(out), n = min(sr, dr)
  for r in 0..<h { memcpy(db.advanced(by: r * dr), sb.advanced(by: r * sr), n) }
  return out
}

final class WindowStreamSink: NSObject, SCStreamOutput, SCStreamDelegate {
  private let lock = NSLock(), writer: AVAssetWriter, input: AVAssetWriterInput
  private let adaptor: AVAssetWriterInputPixelBufferAdaptor
  private var firstPts: CMTime?, lastPts: CMTime = .zero, lastBuf: CVPixelBuffer?
  private(set) var frameCount = 0, streamError: String?
  init(_ w: AVAssetWriter, _ i: AVAssetWriterInput, _ a: AVAssetWriterInputPixelBufferAdaptor) {
    (writer, input, adaptor) = (w, i, a)
  }
  var hasFirstFrame: Bool { lock.withLock { frameCount > 0 } }
  func stream(_ s: SCStream, didStopWithError e: Error) { lock.withLock { streamError = e.localizedDescription } }
  private func setErr(_ fb: String) { streamError = wrErr(writer, fb) }
  func stream(_ s: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
    guard type == .screen, CMSampleBufferIsValid(sb),
          let att = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
          let raw = att.first?[.status] as? Int, SCFrameStatus(rawValue: raw) == .complete,
          let img = CMSampleBufferGetImageBuffer(sb) else { return }
    let pts = CMSampleBufferGetPresentationTimeStamp(sb)
    lock.withLock {
      if writer.status == .failed { return setErr("writer failed") }
      if firstPts == nil {
        guard writer.startWriting() else { return setErr("startWriting failed") }
        writer.startSession(atSourceTime: .zero)
        firstPts = pts
      }
      var rel = CMTimeSubtract(pts, firstPts!)
      if frameCount > 0 && CMTimeCompare(rel, lastPts) <= 0 { rel = CMTimeAdd(lastPts, CMTime(value: 1, timescale: 600)) }
      guard input.isReadyForMoreMediaData else { return }
      guard adaptor.append(img, withPresentationTime: rel) else { return setErr("append failed") }
      (lastPts, frameCount) = (rel, frameCount + 1)
      if let c = copyBGRA(img) { lastBuf = c }
    }
  }
  func appendHold(_ totalSec: Double) {
    lock.withLock {
      guard frameCount > 0, let buf = lastBuf, writer.status == .writing, input.isReadyForMoreMediaData else { return }
      let t = CMTime(seconds: max(totalSec, lastPts.seconds + 0.1), preferredTimescale: 600)
      if CMTimeCompare(t, lastPts) > 0 && adaptor.append(buf, withPresentationTime: t) { (lastPts, frameCount) = (t, frameCount + 1) }
    }
  }
}

func recordWindow(_ args: [String]) async {
  guard CGPreflightScreenCaptureAccess() else { fail("permission", "Screen Recording not granted") }
  guard let out = arg(args, "--out") else { fail("args", "Missing --out") }
  let maxDur = Double(arg(args, "--max-duration") ?? "300") ?? 300.0, fps = max(1, min(30, intArg(args, "--fps", 8)))
  let tid = UInt32(arg(args, "--window-id") ?? "0") ?? 0, pids = parsePids(args)
  await MainActor.run { _ = NSApplication.shared }
  guard let content = try? await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true) else {
    fail("shareable-content", "list failed")
  }
  let win = content.windows.filter { w in
    let own = w.owningApplication?.processID
    return tid > 0 ? (w.windowID == tid && (pids.isEmpty || (own.map(pids.contains) ?? true)))
      : ((own.map(pids.contains) ?? false) && w.isOnScreen && w.frame.width >= 200 && w.frame.height >= 150)
  }.max { ($0.frame.width * $0.frame.height) < ($1.frame.width * $1.frame.height) }
  guard let window = win else { fail("window-not-found", "no window") }
  let (ow, oh) = scaledDims(Double(window.frame.width), Double(window.frame.height), intArg(args, "--max-width", 1440))
  let (wr, inp, adp) = makeWriter(out, ow, oh, intArg(args, "--bitrate", 600_000), fps * 2, true)
  let cfg = SCStreamConfiguration()
  (cfg.width, cfg.height, cfg.showsCursor, cfg.capturesAudio, cfg.pixelFormat) = (
    ow, oh, true, false, kCVPixelFormatType_32BGRA)
  cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
  let sink = WindowStreamSink(wr, inp, adp), queue = DispatchQueue(label: "hwf.window.record")
  let stream = SCStream(filter: SCContentFilter(desktopIndependentWindow: window), configuration: cfg, delegate: sink)
  var gotSig = false
  let srcs = [SIGTERM, SIGINT].map { sig -> DispatchSourceSignal in
    signal(sig, SIG_IGN)
    let s = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    s.setEventHandler { gotSig = true }
    s.resume()
    return s
  }
  do {
    try stream.addStreamOutput(sink, type: .screen, sampleHandlerQueue: queue)
    try await stream.startCapture()
  } catch { fail("start-capture", error.localizedDescription) }
  let start = Date(), readyDl = start.addingTimeInterval(4.0)
  while !sink.hasFirstFrame && sink.streamError == nil && Date() < readyDl { await sleepMs(50) }
  if let err = sink.streamError ?? (sink.hasFirstFrame ? nil : "No frame within 4s") {
    try? await stream.stopCapture()
    fail(sink.streamError != nil ? "capture-init" : "first-frame-timeout", err)
  }
  if let rp = arg(args, "--ready-file"), let d = try? JSONSerialization.data(withJSONObject: [
    "window_id": Int(window.windowID), "pid": Int(window.owningApplication?.processID ?? 0),
    "title": window.title ?? "", "width": ow, "height": oh]) {
    try? d.write(to: URL(fileURLWithPath: rp), options: .atomic)
  }
  let dl = start.addingTimeInterval(maxDur), stopP = arg(args, "--stop-file")
  let stopped = { stopP.map(fm.fileExists) ?? false }
  while !gotSig && sink.streamError == nil && Date() < dl && !stopped() { await sleepMs(120) }
  _ = srcs
  try? await stream.stopCapture()
  queue.sync {}
  sink.appendHold(Date().timeIntervalSince(start))
  await finishWriter(wr, inp)
  jsonOut(["ok": true, "out": out, "window_id": Int(window.windowID),
           "width": ow, "height": oh, "frames": sink.frameCount, "bytes": fileSize(out)])
}

func loadImg(_ p: String) -> CGImage? {
  CGImageSourceCreateWithURL(URL(fileURLWithPath: p) as CFURL, nil)
    .flatMap { CGImageSourceCreateImageAtIndex($0, 0, nil) }
}

func drawPB(_ img: CGImage, _ pool: CVPixelBufferPool, _ w: Int, _ h: Int) -> CVPixelBuffer? {
  var pb: CVPixelBuffer?
  guard CVPixelBufferPoolCreatePixelBuffer(nil, pool, &pb) == 0, let buf = pb else { return nil }
  CVPixelBufferLockBaseAddress(buf, [])
  defer { CVPixelBufferUnlockBaseAddress(buf, []) }
  let info = CGImageAlphaInfo.noneSkipFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue
  guard let base = CVPixelBufferGetBaseAddress(buf),
        let ctx = CGContext(data: base, width: w, height: h, bitsPerComponent: 8, bytesPerRow: CVPixelBufferGetBytesPerRow(buf),
                            space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: info) else { return nil }
  ctx.setFillColor(red: 0.08, green: 0.08, blue: 0.09, alpha: 1.0)
  ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
  ctx.interpolationQuality = .high
  let iw = Double(img.width), ih = Double(img.height), sc = min(Double(w) / iw, Double(h) / ih)
  ctx.draw(img, in: CGRect(x: (Double(w) - iw * sc) / 2, y: (Double(h) - ih * sc) / 2, width: iw * sc, height: ih * sc))
  return buf
}

func encodeFrames(_ args: [String]) async {
  guard let mp = arg(args, "--manifest"), let out = arg(args, "--out") else { fail("args", "Missing args") }
  guard let raw = try? String(contentsOfFile: mp, encoding: .utf8) else { fail("manifest", "Cannot read \(mp)") }
  let dec = JSONDecoder()
  let entries: [FrameEntry] = raw.split(whereSeparator: \.isNewline).compactMap {
    guard let d = $0.data(using: .utf8), let it = try? dec.decode(FrameEntry.self, from: d),
          fm.fileExists(atPath: it.path) else { return nil }
    return it
  }
  guard let f0 = entries.first, let img0 = loadImg(f0.path) else { fail("empty-frames", "No valid frames") }
  let (ow, oh) = scaledDims(Double(img0.width), Double(img0.height), intArg(args, "--max-width", 1440))
  let (wr, inp, adp) = makeWriter(out, ow, oh, intArg(args, "--bitrate", 600_000), 16, false)
  guard wr.startWriting() else { fail("writer-start", wrErr(wr, "startWriting failed")) }
  wr.startSession(atSourceTime: .zero)
  var lastMs: Int64 = -20, lastImg = img0, written = 0
  func push(_ img: CGImage, _ pts: Int64, _ strict: Bool, _ idx: Int = 0) async {
    while !inp.isReadyForMoreMediaData { await sleepMs(10) }
    guard let pool = adp.pixelBufferPool, let pb = drawPB(img, pool, ow, oh) else {
      if strict { fail("pixel-buffer", "Frame \(idx)") }
      return
    }
    if adp.append(pb, withPresentationTime: CMTime(value: pts, timescale: 1000)) { written += 1 }
    else if strict { fail("append", wrErr(wr, "append failed")) }
  }
  for (idx, e) in entries.enumerated() {
    guard let img = (idx == 0 ? img0 : loadImg(e.path)) else { continue }
    let pts = written == 0 ? 0 : max(e.ms, lastMs + 20)
    await push(img, pts, true, idx)
    (lastMs, lastImg) = (pts, img)
  }
  await push(lastImg, max(lastMs + 500, 500), false)
  await finishWriter(wr, inp)
  jsonOut(["ok": true, "out": out, "width": ow, "height": oh, "frames": written, "bytes": fileSize(out)])
}

func verifyVideo(_ args: [String]) async {
  guard let fp = arg(args, "--file") else { fail("args", "Missing --file") }
  guard fm.fileExists(atPath: fp) else { fail("missing", "Missing: \(fp)") }
  let sz = fileSize(fp)
  guard sz > 0 else { fail("empty", "Empty: \(fp)") }
  let asset = AVURLAsset(url: URL(fileURLWithPath: fp))
  do {
    let ok = try await asset.load(.isPlayable), sec = (try await asset.load(.duration)).seconds
    guard ok, let tr = (try await asset.loadTracks(withMediaType: .video)).first else { fail("unplayable", "No video") }
    guard sec.isFinite && sec >= 0.05 else { fail("duration", "Invalid \(sec)s") }
    let szT = (try await tr.load(.naturalSize)).applying(try await tr.load(.preferredTransform))
    let w = Int(abs(szT.width).rounded()), h = Int(abs(szT.height).rounded())
    guard w >= 2 && h >= 2 else { fail("dimensions", "Invalid \(w)x\(h)") }
    let gen = AVAssetImageGenerator(asset: asset)
    gen.appliesPreferredTrackTransform = true
    _ = try await gen.image(at: CMTime(seconds: min(0.1, sec / 2.0), preferredTimescale: 600))
    jsonOut(["ok": true, "file": fp, "bytes": sz, "size_mb": (Double(sz) / 1048576.0 * 100.0).rounded() / 100.0,
             "duration_s": (sec * 100.0).rounded() / 100.0, "width": w, "height": h])
  } catch { fail("decode", error.localizedDescription) }
}

@main
struct HwfRecordHelper {
  static func main() async {
    let args = Array(CommandLine.arguments.dropFirst()), rest = Array(args.dropFirst())
    switch args.first {
    case "windows": listWindows(rest)
    case "record-window": await recordWindow(rest)
    case "encode-frames": await encodeFrames(rest)
    case "verify": await verifyVideo(rest)
    default: fail("args", "Unknown subcommand: \(args.first ?? "")")
    }
  }
}
