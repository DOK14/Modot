// Modot native macOS desktop helper (M4.1 + M4.2).
// Compiled on Apple Silicon (macOS 14+) with Xcode CLT swiftc — zero PyObjC/third-party deps.
// Protocol: newline-delimited JSON-RPC over stdin/stdout with request-ID multiplexing
// and per-PID serial execution queues (cross-app concurrent, same-app serialized).

import Foundation
import AppKit
import ApplicationServices
import CoreGraphics
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers
import Vision

// MARK: - Thread-safe Stdout & Snapshot Store

final class StdoutWriter {
    private let lock = NSLock()
    func send(_ obj: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: []) else { return }
        lock.lock()
        defer { lock.unlock() }
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data([0x0A]))
    }
}

struct WindowSnapshot {
    let version: String
    let pid: pid_t
    let windowNumber: UInt32
    let bounds: [Int]
    let elements: [String: AXUIElement]
    let roles: [String: String]
}

final class SnapshotStore {
    private let lock = NSLock()
    private var seq: Int = 0
    private var order: [String] = []
    private var items: [String: WindowSnapshot] = [:]

    func save(pid: pid_t, windowNumber: UInt32, bounds: [Int],
              elements: [String: AXUIElement], roles: [String: String]) -> String {
        lock.lock()
        defer { lock.unlock() }
        seq += 1
        let ver = String(format: "mac_%04d", seq)
        items[ver] = WindowSnapshot(version: ver, pid: pid, windowNumber: windowNumber,
                                    bounds: bounds, elements: elements, roles: roles)
        order.append(ver)
        while order.count > 16 {
            let old = order.removeFirst()
            items.removeValue(forKey: old)
        }
        return ver
    }

    func get(_ version: String) -> WindowSnapshot? {
        lock.lock()
        defer { lock.unlock() }
        return items[version]
    }

    func latest(pid: pid_t, windowNumber: UInt32) -> WindowSnapshot? {
        lock.lock()
        defer { lock.unlock() }
        for ver in order.reversed() {
            if let snap = items[ver], snap.pid == pid && snap.windowNumber == windowNumber {
                return snap
            }
        }
        return nil
    }
}

final class PidQueuePool {
    private let lock = NSLock()
    private var queues: [pid_t: DispatchQueue] = [:]
    private let general = DispatchQueue(label: "org.modot.macdesktop.general", attributes: .concurrent)

    func queue(for pid: pid_t?) -> DispatchQueue {
        guard let p = pid, p > 0 else { return general }
        lock.lock()
        defer { lock.unlock() }
        if let q = queues[p] { return q }
        let q = DispatchQueue(label: "org.modot.macdesktop.pid.\(p)")
        queues[p] = q
        return q
    }
}

let writer = StdoutWriter()
let snapshots = SnapshotStore()
let pidQueues = PidQueuePool()
let defaultBackingScale: Double = Double(NSScreen.main?.backingScaleFactor ?? 2.0)

// MARK: - Permissions

func permissionStatus() -> [String: Any] {
    let ax = AXIsProcessTrusted()
    let sc = CGPreflightScreenCaptureAccess()
    return [
        "accessibility": ax,
        "screenRecording": sc,
        "accessibilitySettingsUrl": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
        "screenRecordingSettingsUrl": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    ]
}

func openPermissionSettings(kind: String) -> [String: Any] {
    let urlStr: String
    if kind == "screen_recording" || kind == "screenRecording" {
        urlStr = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
    } else {
        urlStr = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
    }
    var opened = false
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    proc.arguments = [urlStr]
    do {
        try proc.run()
        proc.waitUntilExit()
        opened = (proc.terminationStatus == 0)
    } catch {
        opened = false
    }
    return [
        "ok": opened,
        "opened": opened,
        "url": urlStr,
        "permissions": permissionStatus(),
    ]
}

// MARK: - Window Listing & Lookup

let excludedOwnerNames: Set<String> = [
    "Window Server", "Dock", "SystemUIServer", "Control Center",
    "Notification Center", "Spotlight", "Wallpaper", "WindowManager",
]

struct WindowInfoRow {
    let pid: pid_t
    let windowNumber: UInt32
    let appName: String
    let bundleId: String
    let processExe: String
    let title: String
    let bounds: [Int]
    let state: String
}

func enumerateWindows(query: String = "", includeMinimized: Bool = true) -> [WindowInfoRow] {
    let selfPid = ProcessInfo.processInfo.processIdentifier
    let frontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1

    let onScreenRaw = (CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]]) ?? []
    var onScreenIds = Set<UInt32>()
    var frontWindowId: UInt32? = nil
    for item in onScreenRaw {
        let layer = (item[kCGWindowLayer as String] as? NSNumber)?.intValue ?? -1
        guard layer == 0 else { continue }
        guard let num = (item[kCGWindowNumber as String] as? NSNumber)?.uint32Value else { continue }
        onScreenIds.insert(num)
        if frontWindowId == nil, let pidVal = (item[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value, pidVal == frontPid {
            frontWindowId = num
        }
    }

    let allRaw = (CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]]) ?? []
    let q = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    var rows: [WindowInfoRow] = []
    var seen = Set<UInt32>()

    for item in allRaw {
        let layer = (item[kCGWindowLayer as String] as? NSNumber)?.intValue ?? -1
        guard layer == 0 else { continue }
        guard let num = (item[kCGWindowNumber as String] as? NSNumber)?.uint32Value, !seen.contains(num) else { continue }
        guard let pidVal = (item[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value, pidVal > 0, pidVal != selfPid else { continue }
        let alpha = (item[kCGWindowAlpha as String] as? NSNumber)?.doubleValue ?? 1.0
        if alpha <= 0.01 { continue }

        let ownerName = (item[kCGWindowOwnerName as String] as? String) ?? ""
        if excludedOwnerNames.contains(ownerName) { continue }

        guard let running = NSRunningApplication(processIdentifier: pidVal),
              running.activationPolicy == .regular else { continue }

        guard let boundsDict = item[kCGWindowBounds as String] as? [String: Any] else { continue }
        var cgRect = CGRect.zero
        guard CGRectMakeWithDictionaryRepresentation(boundsDict as CFDictionary, &cgRect) else { continue }
        let w = Int(cgRect.size.width.rounded())
        let h = Int(cgRect.size.height.rounded())
        if w < 40 || h < 40 { continue }
        let x = Int(cgRect.origin.x.rounded())
        let y = Int(cgRect.origin.y.rounded())

        let onScreen = onScreenIds.contains(num)
        if !onScreen && !includeMinimized { continue }
        let state: String
        if onScreen && num == frontWindowId {
            state = "visible"
        } else if onScreen {
            state = "visible_background"
        } else {
            state = "minimized"
        }

        let appName: String
        if let loc = running.localizedName, !loc.isEmpty {
            appName = loc
        } else {
            appName = ownerName
        }
        let winName = ((item[kCGWindowName as String] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let title = winName.isEmpty ? appName : winName
        let bundleId = running.bundleIdentifier ?? ""
        let exePath = running.executableURL?.path ?? ""

        if !q.isEmpty {
            let hay = "\(title) \(appName) \(bundleId)".lowercased()
            if !hay.contains(q) { continue }
        }

        seen.insert(num)
        rows.append(WindowInfoRow(
            pid: pidVal, windowNumber: num, appName: appName, bundleId: bundleId,
            processExe: exePath, title: title, bounds: [x, y, w, h], state: state
        ))
    }
    return rows
}

func findWindowRow(pid: pid_t, windowNumber: UInt32) -> WindowInfoRow? {
    for row in enumerateWindows(query: "", includeMinimized: true) {
        if row.pid == pid && row.windowNumber == windowNumber {
            return row
        }
    }
    return nil
}

func handleListTargets(_ params: [String: Any]) -> [String: Any] {
    let query = (params["query"] as? String) ?? ""
    let includeMinimized = (params["include_minimized"] as? Bool) ?? true
    let perms = permissionStatus()
    let rows = enumerateWindows(query: query, includeMinimized: includeMinimized)
    let targets: [[String: Any]] = rows.map { row in
        var dict: [String: Any] = [
            "targetId": "mac:\(row.pid):\(row.windowNumber)",
            "backend": "mac_host_desktop",
            "isolatedInput": false,
            "pid": Int(row.pid),
            "windowNumber": Int(row.windowNumber),
            "appName": row.appName,
            "bundleId": row.bundleId,
            "title": row.title,
            "state": row.state,
            "bounds": row.bounds,
        ]
        if !row.processExe.isEmpty {
            dict["processExe"] = row.processExe
        }
        return dict
    }
    return [
        "ok": true,
        "targets": targets,
        "permissions": perms,
    ]
}

// MARK: - AXUIElement Helpers

func axCopyAttr(_ el: AXUIElement, _ attr: String) -> AnyObject? {
    var val: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(el, attr as CFString, &val)
    guard err == .success, let v = val else { return nil }
    return v
}

func axString(_ el: AXUIElement, _ attr: String) -> String {
    guard let v = axCopyAttr(el, attr) else { return "" }
    if let s = v as? String { return s }
    if let n = v as? NSNumber { return n.stringValue }
    return ""
}

func axBool(_ el: AXUIElement, _ attr: String, defaultVal: Bool = false) -> Bool {
    guard let v = axCopyAttr(el, attr) else { return defaultVal }
    if let b = v as? Bool { return b }
    if let n = v as? NSNumber { return n.boolValue }
    return defaultVal
}

func axPoint(_ el: AXUIElement) -> CGPoint? {
    guard let v = axCopyAttr(el, kAXPositionAttribute as String) else { return nil }
    guard CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
    var pt = CGPoint.zero
    if AXValueGetValue(v as! AXValue, .cgPoint, &pt) { return pt }
    return nil
}

func axSize(_ el: AXUIElement) -> CGSize? {
    guard let v = axCopyAttr(el, kAXSizeAttribute as String) else { return nil }
    guard CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
    var sz = CGSize.zero
    if AXValueGetValue(v as! AXValue, .cgSize, &sz) { return sz }
    return nil
}

func axFrame(_ el: AXUIElement) -> [Int]? {
    guard let pt = axPoint(el), let sz = axSize(el) else { return nil }
    return [Int(pt.x.rounded()), Int(pt.y.rounded()), Int(sz.width.rounded()), Int(sz.height.rounded())]
}

func axActions(_ el: AXUIElement) -> [String] {
    var arr: CFArray?
    guard AXUIElementCopyActionNames(el, &arr) == .success, let list = arr as? [String] else {
        return []
    }
    return list
}

func axIsSettable(_ el: AXUIElement, _ attr: String) -> Bool {
    var settable: DarwinBoolean = false
    guard AXUIElementIsAttributeSettable(el, attr as CFString, &settable) == .success else { return false }
    return settable.boolValue
}

func axChildren(_ el: AXUIElement) -> [AXUIElement] {
    if let arr = axCopyAttr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
        return arr
    }
    return []
}

func resolveAXWindow(pid: pid_t, row: WindowInfoRow) -> AXUIElement? {
    let appEl = AXUIElementCreateApplication(pid)
    // Enable Chromium/Electron accessibility tree automatically (harmless no-op on native apps).
    AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)

    let windows = (axCopyAttr(appEl, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
    if windows.isEmpty {
        if let focused = axCopyAttr(appEl, kAXFocusedWindowAttribute as String),
           CFGetTypeID(focused) == AXUIElementGetTypeID() {
            return (focused as! AXUIElement)
        }
        return nil
    }
    var bestEl: AXUIElement = windows[0]
    var bestScore = Int.max
    for w in windows {
        var score = 0
        if let f = axFrame(w) {
            score += abs(f[0] - row.bounds[0]) + abs(f[1] - row.bounds[1])
            score += (abs(f[2] - row.bounds[2]) + abs(f[3] - row.bounds[3])) * 2
        } else {
            score += 5000
        }
        let t = axString(w, kAXTitleAttribute as String)
        if !t.isEmpty && t == row.title {
            score -= 500
        }
        if score < bestScore {
            bestScore = score
            bestEl = w
        }
    }
    return bestEl
}

func mapAXRole(_ role: String, _ subrole: String) -> String {
    if subrole == "AXSecureTextField" { return "PasswordEdit" }
    if subrole == "AXSearchField" { return "SearchEdit" }
    switch role {
    case "AXButton": return "Button"
    case "AXTextField", "AXTextArea": return "Edit"
    case "AXComboBox", "AXPopUpButton": return "ComboBox"
    case "AXCheckBox": return "CheckBox"
    case "AXRadioButton": return "RadioButton"
    case "AXLink": return "Hyperlink"
    case "AXStaticText": return "Text"
    case "AXMenuItem": return "MenuItem"
    case "AXTab": return "TabItem"
    case "AXSlider": return "Slider"
    case "AXScrollArea": return "ScrollArea"
    case "AXRow", "AXCell": return "ListItem"
    default: return role.hasPrefix("AX") ? String(role.dropFirst(2)) : role
    }
}

func collectAXControls(winEl: AXUIElement, winBounds: [Int], maxNodes: Int) -> ([[String: Any]], [String: AXUIElement], [String: String], String) {
    let limit = max(10, min(maxNodes, 400))
    let deadline = Date().addingTimeInterval(2.5)
    var controls: [[String: Any]] = []
    var handleMap: [String: AXUIElement] = [:]
    var roleMap: [String: String] = [:]
    var textChunks: [String] = []
    var seenTexts = Set<String>()

    var queue: [(AXUIElement, Int)] = [(winEl, 0)]
    var head = 0
    var visited = 0
    let maxVisited = 2000

    let interestingRoles: Set<String> = [
        "AXButton", "AXTextField", "AXTextArea", "AXComboBox", "AXPopUpButton",
        "AXCheckBox", "AXRadioButton", "AXLink", "AXMenuItem", "AXTab",
        "AXSlider", "AXDisclosureTriangle", "AXIncrementor", "AXMenuButton",
        "AXStaticText", "AXRow", "AXCell", "AXScrollArea", "AXSecureTextField",
    ]

    while head < queue.count && controls.count < limit && visited < maxVisited && Date() < deadline {
        let (el, depth) = queue[head]
        head += 1
        visited += 1

        let role = axString(el, kAXRoleAttribute as String)
        let subrole = axString(el, kAXSubroleAttribute as String)
        let isPassword = (role == "AXSecureTextField" || subrole == "AXSecureTextField")
        let title = axString(el, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
        let desc = axString(el, kAXDescriptionAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
        let help = axString(el, kAXHelpAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
        let aid = axString(el, kAXIdentifierAttribute as String)
        let rawVal = isPassword ? "" : axString(el, kAXValueAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)

        let displayName = !title.isEmpty ? title : (!desc.isEmpty ? desc : (!help.isEmpty ? help : (role == "AXStaticText" ? rawVal : aid)))
        if !isPassword && (role == "AXStaticText" || role == "AXTextArea" || role == "AXTextField") {
            let chunk = !rawVal.isEmpty ? rawVal : title
            if !chunk.isEmpty && !seenTexts.contains(chunk) {
                seenTexts.insert(chunk)
                textChunks.append(String(chunk.prefix(800)))
            }
        }

        let actions = axActions(el)
        let settableVal = !isPassword && axIsSettable(el, kAXValueAttribute as String)
        var pats: [String] = []
        if actions.contains(kAXPressAction as String) { pats.append("Invoke") }
        if role == "AXCheckBox" || role == "AXRadioButton" || role == "AXDisclosureTriangle" {
            if !pats.contains("Toggle") { pats.append("Toggle") }
        }
        if settableVal || role == "AXTextField" || role == "AXTextArea" || role == "AXComboBox" || isPassword {
            pats.append("Value")
        }
        if role == "AXPopUpButton" || role == "AXTab" || role == "AXRow" || role == "AXMenuItem" {
            pats.append("SelectionItem")
        }
        if role == "AXScrollArea" { pats.append("Scroll") }

        let shouldEmit = depth > 0 && (interestingRoles.contains(role) || !pats.isEmpty) && (!displayName.isEmpty || !pats.isEmpty || !aid.isEmpty)
        if shouldEmit, let f = axFrame(el), f[2] > 0 && f[3] > 0 {
            let elId = "mac_el_\(controls.count)"
            let relBounds = [f[0] - winBounds[0], f[1] - winBounds[1], f[2], f[3]]
            var item: [String: Any] = [
                "elementId": elId,
                "role": mapAXRole(role, subrole),
                "axRole": role,
                "name": String(displayName.prefix(160)),
                "aid": aid,
                "enabled": axBool(el, kAXEnabledAttribute as String, defaultVal: true),
                "patterns": pats,
                "bounds": relBounds,
                "screenBounds": f,
            ]
            if isPassword {
                item["isPassword"] = true
            } else if !rawVal.isEmpty && (role == "AXTextField" || role == "AXTextArea" || role == "AXComboBox" || role == "AXCheckBox" || role == "AXStaticText") {
                item["value"] = String(rawVal.prefix(200))
            }
            controls.append(item)
            handleMap[elId] = el
            roleMap[elId] = isPassword ? "AXSecureTextField" : role
        }

        if depth < 14 {
            for child in axChildren(el) {
                queue.append((child, depth + 1))
            }
        }
    }

    let joinedText = textChunks.joined(separator: "\n")
    return (controls, handleMap, roleMap, joinedText)
}

// MARK: - ScreenCaptureKit Single-Window Capture & Vision OCR

func captureWindowCGImage(windowNumber: UInt32, maxWidth: Int = 0) -> (CGImage?, String?) {
    guard CGPreflightScreenCaptureAccess() else {
        return (nil, "screen_recording_permission_required")
    }
    let sem = DispatchSemaphore(value: 0)
    var captured: CGImage? = nil
    var errMsg: String? = nil

    SCShareableContent.getExcludingDesktopWindows(false, onScreenWindowsOnly: false) { content, error in
        if let error = error {
            errMsg = "screen_capture_content_error: \(error.localizedDescription)"
            sem.signal()
            return
        }
        guard let scWin = content?.windows.first(where: { $0.windowID == CGWindowID(windowNumber) }) else {
            errMsg = "window_not_capturable"
            sem.signal()
            return
        }
        let filter = SCContentFilter(desktopIndependentWindow: scWin)
        let cfg = SCStreamConfiguration()
        let srcW = max(1.0, Double(scWin.frame.width))
        let srcH = max(1.0, Double(scWin.frame.height))
        let scale = defaultBackingScale
        var targetW = Int((srcW * scale).rounded())
        var targetH = Int((srcH * scale).rounded())
        if maxWidth > 0 && targetW > maxWidth {
            let ratio = Double(maxWidth) / Double(targetW)
            targetW = maxWidth
            targetH = max(1, Int((Double(targetH) * ratio).rounded()))
        }
        cfg.width = targetW
        cfg.height = targetH
        cfg.showsCursor = false
        cfg.capturesAudio = false
        cfg.scalesToFit = true

        SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg) { cgImg, capErr in
            if let capErr = capErr {
                errMsg = "screen_capture_failed: \(capErr.localizedDescription)"
            } else if let cgImg = cgImg {
                captured = cgImg
            } else {
                errMsg = "screen_capture_empty"
            }
            sem.signal()
        }
    }

    if sem.wait(timeout: .now() + 6.0) == .timedOut {
        return (nil, "screen_capture_timeout")
    }
    return (captured, errMsg)
}

func encodeImage(_ cgImage: CGImage, jpegQuality: Double? = nil) -> (Data, String)? {
    let data = NSMutableData()
    let uti: CFString = (jpegQuality != nil) ? (UTType.jpeg.identifier as CFString) : (UTType.png.identifier as CFString)
    let mime = (jpegQuality != nil) ? "image/jpeg" : "image/png"
    guard let dest = CGImageDestinationCreateWithData(data, uti, 1, nil) else { return nil }
    var props: [CFString: Any] = [:]
    if let q = jpegQuality {
        props[kCGImageDestinationLossyCompressionQuality] = q
    }
    CGImageDestinationAddImage(dest, cgImage, props as CFDictionary)
    guard CGImageDestinationFinalize(dest) else { return nil }
    return (data as Data, mime)
}

func cropImage(_ cgImage: CGImage, winBounds: [Int], crop: [Int]) -> CGImage? {
    let winW = max(1.0, Double(winBounds[2]))
    let winH = max(1.0, Double(winBounds[3]))
    let scaleX = Double(cgImage.width) / winW
    let scaleY = Double(cgImage.height) / winH
    let rx = max(0.0, Double(crop[0]) * scaleX)
    let ry = max(0.0, Double(crop[1]) * scaleY)
    let rw = min(Double(cgImage.width) - rx, max(1.0, Double(crop[2]) * scaleX))
    let rh = min(Double(cgImage.height) - ry, max(1.0, Double(crop[3]) * scaleY))
    guard rw >= 1.0 && rh >= 1.0 else { return nil }
    return cgImage.cropping(to: CGRect(x: rx, y: ry, width: rw, height: rh))
}

func runVisionOCR(_ cgImage: CGImage, originX: Double, originY: Double, refW: Double, refH: Double) -> ([[String: Any]], String) {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.recognitionLanguages = ["zh-Hans", "en-US"]

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        return ([], "")
    }
    guard let observations = request.results else { return ([], "") }
    var lines: [[String: Any]] = []
    var rawTexts: [String] = []
    for obs in observations {
        guard let cand = obs.topCandidates(1).first else { continue }
        let text = cand.string.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.isEmpty { continue }
        let box = obs.boundingBox
        let bx = Int((originX + Double(box.origin.x) * refW).rounded())
        let by = Int((originY + (1.0 - Double(box.origin.y) - Double(box.size.height)) * refH).rounded())
        let bw = max(1, Int((Double(box.size.width) * refW).rounded()))
        let bh = max(1, Int((Double(box.size.height) * refH).rounded()))
        lines.append([
            "text": text,
            "bounds": [bx, by, bw, bh],
            "center": [bx + bw / 2, by + bh / 2],
            "confidence": Double((Double(cand.confidence) * 1000.0).rounded() / 1000.0),
        ])
        rawTexts.append(text)
    }
    // Sort top-to-bottom, left-to-right for natural reading order.
    lines.sort { a, b in
        let ab = (a["bounds"] as? [Int]) ?? [0, 0, 0, 0]
        let bb = (b["bounds"] as? [Int]) ?? [0, 0, 0, 0]
        if abs(ab[1] - bb[1]) > 8 { return ab[1] < bb[1] }
        return ab[0] < bb[0]
    }
    return (lines, lines.compactMap { $0["text"] as? String }.joined(separator: "\n"))
}

// MARK: - Observe & Capture Frame Handlers (M4.1)

func handleCaptureFrame(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = params["pid"] as? Int, let winNum = params["windowNumber"] as? Int else {
        return ["ok": false, "errorCode": "invalid_target", "error": "缺少目标窗口标识"]
    }
    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    let maxWidth = (params["max_width"] as? Int) ?? 784
    guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
        return ["ok": false, "errorCode": "window_closed", "error": "目标窗口已关闭"]
    }
    let (cgImg, capErr) = captureWindowCGImage(windowNumber: windowNumber, maxWidth: maxWidth)
    guard let img = cgImg else {
        let code = (capErr == "screen_recording_permission_required") ? "screen_recording_permission_required" : "capture_failed"
        return [
            "ok": false,
            "errorCode": code,
            "error": capErr ?? "无法抓取单窗实时画面",
            "windowState": row.state,
            "windowBounds": row.bounds,
            "title": row.title,
            "permissions": permissionStatus(),
        ]
    }
    guard let (encoded, mime) = encodeImage(img, jpegQuality: 0.78) else {
        return ["ok": false, "errorCode": "encode_failed", "error": "画面编码失败"]
    }
    let dataUrl = "data:\(mime);base64," + encoded.base64EncodedString()
    return [
        "ok": true,
        "mime": mime,
        "width": img.width,
        "height": img.height,
        "dataUrl": dataUrl,
        "title": row.title,
        "windowState": row.state,
        "windowBounds": row.bounds,
    ]
}

func handleObserveWindow(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = params["pid"] as? Int, let winNum = params["windowNumber"] as? Int else {
        return ["ok": false, "errorCode": "invalid_target", "error": "缺少目标窗口标识"]
    }
    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    let capture = ((params["capture"] as? String) ?? "none").lowercased()
    let ocrMode = ((params["ocr"] as? String) ?? "auto").lowercased()
    let maxNodes = (params["max_nodes"] as? Int) ?? 160
    let textOffset = max(0, (params["text_offset"] as? Int) ?? 0)
    let maxTextChars = max(200, min((params["max_text_chars"] as? Int) ?? 6000, 20000))
    let cropBounds = params["crop_bounds"] as? [Int]
    let elementId = (params["element_id"] as? String) ?? ""

    guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
        return ["ok": false, "errorCode": "window_closed", "error": "目标窗口已关闭，请重新调用 desktop_list_targets。"]
    }

    let t0 = Date()
    let perms = permissionStatus()
    let axTrusted = (perms["accessibility"] as? Bool) ?? false

    var controls: [[String: Any]] = []
    var handleMap: [String: AXUIElement] = [:]
    var roleMap: [String: String] = [:]
    var rawText = ""
    var axNotice: String? = nil

    if axTrusted {
        if let winEl = resolveAXWindow(pid: pid, row: row) {
            (controls, handleMap, roleMap, rawText) = collectAXControls(winEl: winEl, winBounds: row.bounds, maxNodes: maxNodes)
        } else {
            axNotice = "未能通过 AXUIElement 读取该窗口控件树（窗口可能最小化或未暴露可访问性接口），可使用 capture='window' 配合 Vision OCR 查看。"
        }
    } else {
        axNotice = "尚未授予 Modot「辅助功能」权限，无法读取 macOS 应用控件树；请在「系统设置 → 隐私与安全性 → 辅助功能」勾选 Modot。"
    }

    let snapVer = snapshots.save(pid: pid, windowNumber: windowNumber, bounds: row.bounds,
                                 elements: handleMap, roles: roleMap)

    var result: [String: Any] = [
        "ok": true,
        "targetId": "mac:\(pid):\(windowNumber)",
        "executionBackend": "mac_host_desktop",
        "isolatedInput": false,
        "snapshotVersion": snapVer,
        "title": row.title,
        "app": row.appName,
        "appName": row.appName,
        "bundleId": row.bundleId,
        "windowState": row.state,
        "bounds": row.bounds,
        "viewport": ["width": row.bounds[2], "height": row.bounds[3], "w": row.bounds[2], "h": row.bounds[3]],
        "controlCount": controls.count,
        "controls": controls,
        "permissions": perms,
        "canObserve": axTrusted || ((perms["screenRecording"] as? Bool) ?? false),
        "canControl": axTrusted,
        "elapsedMs": Int(Date().timeIntervalSince(t0) * 1000),
    ]

    if !rawText.isEmpty {
        let chars = Array(rawText)
        let start = min(textOffset, chars.count)
        let end = min(start + maxTextChars, chars.count)
        let slice = String(chars[start..<end])
        let hasMore = end < chars.count
        result["contentText"] = slice
        result["contentTextOffset"] = start
        result["contentTextLength"] = chars.count
        result["contentTextHasMore"] = hasMore
        if hasMore { result["contentTextNextOffset"] = end }
        result["contentTextComplete"] = !hasMore
    }

    if let note = axNotice {
        result["notice"] = note
    }

    let wantsCapture = (capture == "window" || capture == "region")
    let wantsOcr = (ocrMode == "always") || (ocrMode == "auto" && (wantsCapture || controls.count < 6))
    if wantsCapture || wantsOcr {
        let (cgImg, capErr) = captureWindowCGImage(windowNumber: windowNumber, maxWidth: 0)
        if let fullImg = cgImg {
            var targetImg = fullImg
            var originX = 0.0
            var originY = 0.0
            var refW = Double(row.bounds[2])
            var refH = Double(row.bounds[3])
            var usedCrop: [Int]? = nil

            if capture == "region" {
                var rect = (cropBounds?.count == 4) ? cropBounds : nil
                if rect == nil && !elementId.isEmpty {
                    if let hit = controls.first(where: { ($0["elementId"] as? String) == elementId }),
                       let b = hit["bounds"] as? [Int], b.count == 4 {
                        let pad = 24
                        rect = [max(0, b[0] - pad), max(0, b[1] - pad), b[2] + pad * 2, b[3] + pad * 2]
                    }
                }
                if let r = rect, let cropped = cropImage(fullImg, winBounds: row.bounds, crop: r) {
                    targetImg = cropped
                    originX = Double(r[0])
                    originY = Double(r[1])
                    refW = Double(r[2])
                    refH = Double(r[3])
                    usedCrop = r
                }
            }

            if wantsOcr {
                let (ocrLines, ocrText) = runVisionOCR(targetImg, originX: originX, originY: originY, refW: refW, refH: refH)
                result["ocrLines"] = ocrLines
                result["ocrLineCount"] = ocrLines.count
                result["ocrText"] = ocrText
                result["ocrEngine"] = "apple_vision"
            }

            if wantsCapture {
                if let (pngData, mime) = encodeImage(targetImg, jpegQuality: nil) {
                    let b64 = pngData.base64EncodedString()
                    var srcDict: [String: Any] = [
                        "kind": "desktop-capture",
                        "targetId": "mac:\(pid):\(windowNumber)",
                        "captureMode": capture,
                    ]
                    if let c = usedCrop { srcDict["crop"] = c }
                    result["image"] = [
                        "name": "mac_\(windowNumber)_\(snapVer).png",
                        "bytes": pngData.count,
                        "mime": mime,
                        "format": "PNG",
                        "width": targetImg.width,
                        "height": targetImg.height,
                        "data_url": "data:\(mime);base64,\(b64)",
                        "source": srcDict,
                    ]
                    result["captureMode"] = capture
                }
            }
        } else if let err = capErr {
            result["captureError"] = err
            if err == "screen_recording_permission_required" {
                result["permissionRequired"] = "screen_recording"
                result["permissionHint"] = "请在「系统设置 → 隐私与安全性 → 屏幕录制」勾选 Modot 后重试单窗截图与 Vision OCR。"
            }
        }
    }

    if !axTrusted && !wantsCapture {
        result["permissionRequired"] = "accessibility"
        result["permissionHint"] = "请在「系统设置 → 隐私与安全性 → 辅助功能」勾选 Modot 以读取控件树并启用后台操作。"
    }
    return result
}

// MARK: - Dispatch Loop

func dispatchRequest(method: String, params: [String: Any]) -> [String: Any] {
    switch method {
    case "ping":
        return ["ok": true, "platform": "darwin", "permissions": permissionStatus()]
    case "permissions":
        return ["ok": true, "permissions": permissionStatus()]
    case "open_permission_settings":
        return openPermissionSettings(kind: (params["kind"] as? String) ?? "accessibility")
    case "list_targets":
        return handleListTargets(params)
    case "observe_window":
        return handleObserveWindow(params)
    case "capture_frame":
        return handleCaptureFrame(params)
    case "focus":
        return ["ok": true, "skipped": true]
    default:
        return ["ok": false, "errorCode": "unsupported_method", "error": "未知的 macOS 桌面助手方法：\(method)"]
    }
}

func runServer() {
    let stdin = FileHandle.standardInput
    var buffer = Data()
    while true {
        let chunk = stdin.availableData
        if chunk.isEmpty { break }
        buffer.append(chunk)
        while let nl = buffer.firstIndex(of: 0x0A) {
            let lineData = buffer.subdata(in: 0..<nl)
            buffer.removeSubrange(0...nl)
            guard !lineData.isEmpty else { continue }
            guard let req = (try? JSONSerialization.jsonObject(with: lineData)) as? [String: Any] else { continue }
            let reqId = (req["id"] as? String) ?? ""
            let method = (req["method"] as? String) ?? ""
            let params = (req["params"] as? [String: Any]) ?? [:]
            if method == "shutdown" {
                writer.send(["id": reqId, "result": ["ok": true]])
                return
            }
            let targetPid: pid_t? = (params["pid"] as? Int).map { pid_t($0) }
            // Monitor frame sampling runs concurrently so it never blocks behind an action on another app.
            let queue = (method == "capture_frame" || method == "list_targets" || method == "permissions" || method == "ping")
                ? pidQueues.queue(for: nil)
                : pidQueues.queue(for: targetPid)
            queue.async {
                autoreleasepool {
                    let res = dispatchRequest(method: method, params: params)
                    writer.send(["id": reqId, "result": res])
                }
            }
        }
    }
}

if CommandLine.arguments.contains("--permissions") {
    let out = ["ok": true, "permissions": permissionStatus()] as [String: Any]
    if let data = try? JSONSerialization.data(withJSONObject: out, options: [.prettyPrinted]) {
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data([0x0A]))
    }
    exit(0)
} else if CommandLine.arguments.contains("--list-targets") {
    let out = handleListTargets([:])
    if let data = try? JSONSerialization.data(withJSONObject: out, options: [.prettyPrinted]) {
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data([0x0A]))
    }
    exit(0)
} else {
    runServer()
}
