// Modot native macOS desktop helper (M4.1 + M4.2).
// Compiled on Apple Silicon (macOS 14+) with Xcode CLT swiftc — zero PyObjC/third-party deps.
// Protocol: newline-delimited JSON-RPC over stdin/stdout with request-ID multiplexing
// and per-PID serial execution queues (cross-app concurrent, same-app serialized).

import Foundation
import AppKit
import ApplicationServices
import Carbon.HIToolbox
import CoreGraphics
import CoreImage
import CoreMedia
import CoreVideo
import ImageIO
import QuartzCore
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
    private let bootRand: String = String(UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(8)).lowercased()
    private var seq: Int = 0
    private var order: [String] = []
    private var items: [String: WindowSnapshot] = [:]

    func save(pid: pid_t, windowNumber: UInt32, bounds: [Int],
              elements: [String: AXUIElement], roles: [String: String]) -> String {
        lock.lock()
        defer { lock.unlock() }
        seq += 1
        let ver = "sv_\(bootRand)_\(windowNumber)_\(seq)"
        items[ver] = WindowSnapshot(version: ver, pid: pid, windowNumber: windowNumber,
                                    bounds: bounds, elements: elements, roles: roles)
        order.append(ver)
        while order.count > 24 {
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
let kAXFullScreenAttribute: String = "AXFullScreen"

// MARK: - Per-Display Backing Scale & Geometry Helpers

struct DisplayScreenSnapshot {
    let frame: CGRect
    let visibleFrame: CGRect
    let cgFrame: CGRect
    let backingScale: CGFloat
}

struct DisplaySnapshots {
    let primaryHeight: CGFloat
    let mainScale: CGFloat
    let screens: [DisplayScreenSnapshot]
}

func captureDisplaySnapshots() -> DisplaySnapshots {
    return runOnMainSync { () -> DisplaySnapshots in
        let all = NSScreen.screens
        let ph: CGFloat = all.first?.frame.height ?? 900.0
        let rawMainScale: CGFloat = NSScreen.main?.backingScaleFactor ?? all.first?.backingScaleFactor ?? 2.0
        let safeMainScale: CGFloat = rawMainScale > 0 ? rawMainScale : 2.0
        let list: [DisplayScreenSnapshot] = all.map { (scr: NSScreen) -> DisplayScreenSnapshot in
            let f = scr.frame
            let cgY = ph - f.origin.y - f.size.height
            let cgRect = CGRect(x: f.origin.x, y: cgY, width: f.size.width, height: f.size.height)
            let sc: CGFloat = scr.backingScaleFactor > 0 ? scr.backingScaleFactor : safeMainScale
            return DisplayScreenSnapshot(frame: f, visibleFrame: scr.visibleFrame, cgFrame: cgRect, backingScale: sc)
        }
        return DisplaySnapshots(primaryHeight: ph, mainScale: safeMainScale, screens: list)
    }
}

func resolveDisplaySnapshot(
    forWindowBounds cgBounds: CGRect,
    primaryHeight: CGFloat,
    screens: [DisplayScreenSnapshot]
) -> DisplayScreenSnapshot? {
    guard !screens.isEmpty else { return nil }
    let w = max(CGFloat(1.0), cgBounds.size.width)
    let h = max(CGFloat(1.0), cgBounds.size.height)
    let appKitRect = CGRect(
        x: cgBounds.origin.x,
        y: primaryHeight - cgBounds.origin.y - h,
        width: w,
        height: h
    )
    var best: DisplayScreenSnapshot? = nil
    var bestArea: CGFloat = 0.0
    for scr in screens {
        let inter = scr.frame.intersection(appKitRect)
        if !inter.isNull && !inter.isEmpty {
            let area = inter.size.width * inter.size.height
            if area > bestArea {
                bestArea = area
                best = scr
            }
        }
    }
    if let matched = best {
        return matched
    }
    let centerPt = CGPoint(x: appKitRect.midX, y: appKitRect.midY)
    if let centerHit = screens.first(where: { $0.frame.contains(centerPt) }) {
        return centerHit
    }
    return nil
}

func backingScaleFactor(forWindowBounds cgBounds: CGRect) -> CGFloat {
    let snap = captureDisplaySnapshots()
    if let matched = resolveDisplaySnapshot(forWindowBounds: cgBounds, primaryHeight: snap.primaryHeight, screens: snap.screens) {
        return matched.backingScale
    }
    return snap.mainScale
}

func backingScaleFactor(forBounds bounds: [Int]) -> CGFloat {
    guard bounds.count >= 4 else {
        let snap = captureDisplaySnapshots()
        return snap.mainScale
    }
    let rect = CGRect(
        x: CGFloat(bounds[0]),
        y: CGFloat(bounds[1]),
        width: CGFloat(max(1, bounds[2])),
        height: CGFloat(max(1, bounds[3]))
    )
    return backingScaleFactor(forWindowBounds: rect)
}

func boundsMatchesDisplayFullScreen(_ cgRect: CGRect, screens: [DisplayScreenSnapshot]) -> Bool {
    for scr in screens {
        let df = scr.cgFrame
        let dx = abs(cgRect.origin.x - df.origin.x)
        let dw = abs(cgRect.size.width - df.size.width)
        let dy = cgRect.origin.y - df.origin.y
        let dh = abs(cgRect.size.height - df.size.height)
        let exactMatch = (dx <= 8.0 && abs(dy) <= 8.0 && dw <= 8.0 && dh <= 8.0)
        // Native macOS full-screen on notched displays may start just below the camera housing (~32-44pt) and reach display bottom.
        let notchMatch = (dx <= 8.0 && dw <= 8.0 && dy >= -4.0 && dy <= 48.0 && abs((cgRect.origin.y + cgRect.size.height) - (df.origin.y + df.size.height)) <= 8.0)
        if exactMatch || notchMatch {
            return true
        }
    }
    return false
}

func lookupWindowBoundsCG(_ windowNumber: UInt32) -> CGRect? {
    let info = (CGWindowListCopyWindowInfo([.optionIncludingWindow], CGWindowID(windowNumber)) as? [[String: Any]]) ?? [[String: Any]]()
    guard let first = info.first,
          let boundsDict = first[kCGWindowBounds as String] as? [String: Any] else {
        return nil
    }
    var cgRect = CGRect.zero
    guard CGRectMakeWithDictionaryRepresentation(boundsDict as CFDictionary, &cgRect) else {
        return nil
    }
    return cgRect
}

// MARK: - Permissions & Code Signature Introspection

struct CodeSignMeta {
    let appPath: String
    let isAdhoc: Bool
    let signingMode: String
    let designatedRequirement: String
}

let cachedSignMeta: CodeSignMeta = {
    let exeUrl = URL(fileURLWithPath: CommandLine.arguments.first ?? "").resolvingSymlinksInPath()
    var cur = exeUrl
    var appPath = exeUrl.path
    while cur.path != "/" && !cur.path.isEmpty {
        if cur.pathExtension.lowercased() == "app" {
            appPath = cur.path
            break
        }
        cur = cur.deletingLastPathComponent()
    }
    var designated = ""
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/codesign")
    proc.arguments = ["-d", "-r", "-", appPath]
    let pipe = Pipe()
    proc.standardOutput = pipe
    proc.standardError = pipe
    do {
        try proc.run()
        let raw = pipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        if let text = String(data: raw, encoding: .utf8) {
            for line in text.components(separatedBy: "\n") {
                let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
                if trimmed.hasPrefix("designated =>") {
                    designated = trimmed
                    break
                }
            }
        }
    } catch {
        designated = ""
    }
    let isAdhoc = designated.isEmpty || designated.contains("cdhash H\"")
    return CodeSignMeta(
        appPath: appPath,
        isAdhoc: isAdhoc,
        signingMode: isAdhoc ? "adhoc" : "certificate",
        designatedRequirement: designated
    )
}()

final class ScreenCaptureProbeCache {
    private let lock = NSLock()
    private var lastAt: Date? = nil
    private var lastOk: Bool = false
    private var lastError: String? = nil

    func probe(maxAge: TimeInterval = 10.0) -> (Bool, String?) {
        lock.lock()
        if let at = lastAt, Date().timeIntervalSince(at) <= maxAge {
            let ok = lastOk
            let err = lastError
            lock.unlock()
            return (ok, err)
        }
        lock.unlock()

        let sem = DispatchSemaphore(value: 0)
        var ok = false
        var errStr: String? = nil
        SCShareableContent.getExcludingDesktopWindows(true, onScreenWindowsOnly: true) { content, error in
            if let error = error {
                ok = false
                errStr = error.localizedDescription
            } else if content != nil {
                ok = true
                errStr = nil
            } else {
                ok = false
                errStr = "screen_capture_content_empty"
            }
            sem.signal()
        }
        if sem.wait(timeout: .now() + 1.5) == .timedOut {
            ok = false
            errStr = "screen_capture_probe_timeout"
        }

        lock.lock()
        lastAt = Date()
        lastOk = ok
        lastError = errStr
        lock.unlock()
        return (ok, errStr)
    }

    func invalidate() {
        lock.lock()
        lastAt = nil
        lock.unlock()
    }
}

let sckProbeCache = ScreenCaptureProbeCache()

func hostModeName() -> String {
    #if MODOT_DYLIB
    return "in_process_dylib"
    #else
    return "cli_subprocess"
    #endif
}

func permissionStatus(probeSck: Bool = false) -> [String: Any] {
    let ax = AXIsProcessTrusted()
    let scPreflight = CGPreflightScreenCaptureAccess()
    var scEffective = scPreflight
    var scError: String? = nil
    if probeSck && scPreflight {
        let (ok, err) = sckProbeCache.probe(maxAge: 10.0)
        scEffective = ok
        scError = err
    }
    var out: [String: Any] = [
        "accessibility": ax,
        "screenRecording": scEffective,
        "screenRecordingPreflight": scPreflight,
        "hostMode": hostModeName(),
        "hostPid": Int(ProcessInfo.processInfo.processIdentifier),
        "appPath": cachedSignMeta.appPath,
        "isAdhoc": cachedSignMeta.isAdhoc,
        "signingMode": cachedSignMeta.signingMode,
        "designatedRequirement": cachedSignMeta.designatedRequirement,
        "accessibilitySettingsUrl": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
        "screenRecordingSettingsUrl": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    ]
    if let err = scError {
        out["screenRecordingError"] = err
    }
    return out
}

func requestPermission(kind: String, openSettings: Bool = false) -> [String: Any] {
    let k = kind.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    var promptedAx = false
    var promptedSc = false
    var openedUrl: String? = nil

    if k == "accessibility" || k == "all" || k == "both" {
        let opts = ["AXTrustedCheckOptionPrompt": true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
        promptedAx = true
    }
    if k == "screen_recording" || k == "screenrecording" || k == "all" || k == "both" {
        _ = CGRequestScreenCaptureAccess()
        sckProbeCache.invalidate()
        promptedSc = true
    }

    let perms = permissionStatus(probeSck: true)
    let axOk = (perms["accessibility"] as? Bool) ?? false
    let scOk = (perms["screenRecording"] as? Bool) ?? false

    if openSettings {
        if (k == "screen_recording" || k == "screenrecording") && !scOk {
            let r = openPermissionSettings(kind: "screen_recording")
            openedUrl = r["url"] as? String
        } else if k == "accessibility" && !axOk {
            let r = openPermissionSettings(kind: "accessibility")
            openedUrl = r["url"] as? String
        } else if k == "all" || k == "both" {
            if !axOk {
                let r = openPermissionSettings(kind: "accessibility")
                openedUrl = r["url"] as? String
            } else if !scOk {
                let r = openPermissionSettings(kind: "screen_recording")
                openedUrl = r["url"] as? String
            }
        }
    }

    var res: [String: Any] = [
        "ok": true,
        "kind": k,
        "promptedAccessibility": promptedAx,
        "promptedScreenRecording": promptedSc,
        "permissions": perms,
    ]
    if let u = openedUrl { res["openedUrl"] = u }
    return res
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
    let isMinimized: Bool
    let isFullScreen: Bool
    let onOtherSpace: Bool
    let displayBackingScale: Double
}

struct AXWindowStateEntry {
    let frame: [Int]?
    let title: String
    let isMinimized: Bool
    let isFullScreen: Bool
}

struct AXPidWindowStateCache {
    let queriedOk: Bool
    let entries: [AXWindowStateEntry]
}

func fetchAXWindowStates(for pid: pid_t) -> AXPidWindowStateCache {
    let appEl = AXUIElementCreateApplication(pid)
    _ = AXUIElementSetMessagingTimeout(appEl, 0.25)
    var val: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &val)
    guard err == .success, let axWins = val as? [AXUIElement] else {
        return AXPidWindowStateCache(queriedOk: false, entries: [AXWindowStateEntry]())
    }
    var entries: [AXWindowStateEntry] = []
    entries.reserveCapacity(axWins.count)
    for w in axWins {
        _ = AXUIElementSetMessagingTimeout(w, 0.15)
        let f = axFrame(w)
        let t = axString(w, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
        let minFlag = axBool(w, kAXMinimizedAttribute as String, defaultVal: false)
        let fsFlag = axBool(w, kAXFullScreenAttribute, defaultVal: false)
        entries.append(AXWindowStateEntry(frame: f, title: t, isMinimized: minFlag, isFullScreen: fsFlag))
    }
    return AXPidWindowStateCache(queriedOk: true, entries: entries)
}

func matchAXWindowState(
    entries: [AXWindowStateEntry],
    bounds: [Int],
    title: String
) -> AXWindowStateEntry? {
    guard !entries.isEmpty, bounds.count >= 4 else { return nil }
    var bestEntry: AXWindowStateEntry? = nil
    var bestScore = Int.max
    for entry in entries {
        var score = Int.max
        let titleMatches = !title.isEmpty && !entry.title.isEmpty && entry.title == title
        if let f = entry.frame, f.count >= 4 {
            let posDiff = abs(f[0] - bounds[0]) + abs(f[1] - bounds[1])
            let sizeDiff = abs(f[2] - bounds[2]) + abs(f[3] - bounds[3])
            if posDiff <= 28 && sizeDiff <= 28 {
                score = posDiff + sizeDiff * 2 - (titleMatches ? 120 : 0)
            } else if titleMatches && sizeDiff <= 48 {
                score = 200 + sizeDiff * 2
            } else if entry.isMinimized && sizeDiff <= 16 && (titleMatches || title.isEmpty || entry.title.isEmpty) {
                score = 350 + sizeDiff * 2
            }
        } else if titleMatches {
            score = 400
        }
        if score < bestScore {
            bestScore = score
            bestEntry = entry
        }
    }
    return bestEntry
}

func enumerateWindows(query: String = "", includeMinimized: Bool = true) -> [WindowInfoRow] {
    let selfPid = ProcessInfo.processInfo.processIdentifier
    let frontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
    let displaySnap = captureDisplaySnapshots()
    let axTrusted = AXIsProcessTrusted()

    let onScreenRaw = (CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]]) ?? [[String: Any]]()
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

    let allRaw = (CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]]) ?? [[String: Any]]()
    let q = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    var rows: [WindowInfoRow] = []
    var seen = Set<UInt32>()
    var axCacheByPid: [pid_t: AXPidWindowStateCache] = [:]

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
        let selfBundleId = Bundle.main.bundleIdentifier ?? "org.modot.desktop.local"
        if let bid = running.bundleIdentifier, !bid.isEmpty && (bid == selfBundleId || bid == "org.modot.desktop.local") {
            continue
        }

        guard let boundsDict = item[kCGWindowBounds as String] as? [String: Any] else { continue }
        var cgRect = CGRect.zero
        guard CGRectMakeWithDictionaryRepresentation(boundsDict as CFDictionary, &cgRect) else { continue }
        let w = Int(cgRect.size.width.rounded())
        let h = Int(cgRect.size.height.rounded())
        if w < 40 || h < 40 { continue }
        let x = Int(cgRect.origin.x.rounded())
        let y = Int(cgRect.origin.y.rounded())
        let boundsArr = [x, y, w, h]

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

        let cgIsOnscreenVal = (item[kCGWindowIsOnscreen as String] as? NSNumber)?.boolValue
        let isOnscreen = cgIsOnscreenVal ?? onScreenIds.contains(num)
        let matchesDisplayFS = boundsMatchesDisplayFullScreen(cgRect, screens: displaySnap.screens)

        var isMinimized = false
        var isFullScreen = false

        if axTrusted {
            let pidKey = pid_t(pidVal)
            let pidCache: AXPidWindowStateCache
            if let existing = axCacheByPid[pidKey] {
                pidCache = existing
            } else {
                let fetched = fetchAXWindowStates(for: pidKey)
                axCacheByPid[pidKey] = fetched
                pidCache = fetched
            }
            if pidCache.queriedOk {
                if let axMatch = matchAXWindowState(entries: pidCache.entries, bounds: boundsArr, title: title) {
                    isMinimized = axMatch.isMinimized
                    isFullScreen = axMatch.isFullScreen || (!isOnscreen && !isMinimized && matchesDisplayFS)
                } else if !isOnscreen {
                    // When AX is trusted and kAXWindowsAttribute succeeded, minimized windows are present in AX,
                    // whereas windows on other Spaces / native Full-Screen Spaces are absent from the current Space's AX list.
                    isMinimized = false
                    isFullScreen = matchesDisplayFS
                } else {
                    isMinimized = false
                    isFullScreen = false
                }
            } else {
                // AX IPC failed for this PID; fall back safely without mislabeling fullscreen Spaces as minimized.
                isFullScreen = !isOnscreen && matchesDisplayFS
                isMinimized = !isOnscreen && !matchesDisplayFS
            }
        } else {
            // AX unavailable: only treat as minimized when truly offscreen and not fullscreen-sized.
            isFullScreen = !isOnscreen && matchesDisplayFS
            isMinimized = !isOnscreen && !matchesDisplayFS
        }

        let onOtherSpace = !isOnscreen && !isMinimized
        if isMinimized && !includeMinimized { continue }

        let state: String
        if isMinimized {
            state = "minimized"
        } else if onOtherSpace {
            state = isFullScreen ? "fullscreen_other_space" : "other_space"
        } else if isFullScreen && num == frontWindowId {
            state = "fullscreen"
        } else if isOnscreen && num == frontWindowId {
            state = "visible"
        } else {
            state = "visible_background"
        }

        let matchedDisplay = resolveDisplaySnapshot(
            forWindowBounds: cgRect,
            primaryHeight: displaySnap.primaryHeight,
            screens: displaySnap.screens
        )
        let displayScale = Double(matchedDisplay?.backingScale ?? displaySnap.mainScale)

        seen.insert(num)
        rows.append(WindowInfoRow(
            pid: pidVal,
            windowNumber: num,
            appName: appName,
            bundleId: bundleId,
            processExe: exePath,
            title: title,
            bounds: boundsArr,
            state: state,
            isMinimized: isMinimized,
            isFullScreen: isFullScreen,
            onOtherSpace: onOtherSpace,
            displayBackingScale: displayScale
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
    #if MODOT_DYLIB
    let perms = permissionStatus(probeSck: true)
    #else
    let perms = permissionStatus(probeSck: paramBool(params, "probe_sck", defaultVal: false))
    #endif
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
            "minimized": row.isMinimized,
            "isMinimized": row.isMinimized,
            "isFullScreen": row.isFullScreen,
            "onOtherSpace": row.onOtherSpace,
            "displayBackingScale": row.displayBackingScale,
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
    _ = AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)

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

// MARK: - ScreenCaptureKit Single-Window Capture (+ screencapture -l Fallback) & Vision OCR

struct CachedWindowFrame {
    let windowNumber: UInt32
    let maxWidth: Int
    let capturedAt: Date
    let image: CGImage
    let engine: String
    let stats: ImageStats
}

final class CaptureFallbackState {
    private let lock = NSLock()
    private var preferIsolatedUntil: Date? = nil
    private var cachedFrame: CachedWindowFrame? = nil

    func shouldPreferIsolated() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if let until = preferIsolatedUntil, Date() < until { return true }
        return false
    }

    func markPreferIsolated(seconds: TimeInterval = 60.0) {
        lock.lock()
        defer { lock.unlock() }
        preferIsolatedUntil = Date().addingTimeInterval(seconds)
    }

    func clearPreferIsolated() {
        lock.lock()
        defer { lock.unlock() }
        preferIsolatedUntil = nil
    }

    func saveFrame(windowNumber: UInt32, maxWidth: Int, image: CGImage, engine: String, stats: ImageStats) {
        lock.lock()
        defer { lock.unlock() }
        cachedFrame = CachedWindowFrame(
            windowNumber: windowNumber,
            maxWidth: maxWidth,
            capturedAt: Date(),
            image: image,
            engine: engine,
            stats: stats
        )
    }

    func recentFrame(windowNumber: UInt32, maxWidth: Int, maxAge: TimeInterval = 0.40) -> CachedWindowFrame? {
        lock.lock()
        defer { lock.unlock() }
        guard let f = cachedFrame,
              f.windowNumber == windowNumber,
              Date().timeIntervalSince(f.capturedAt) <= maxAge else {
            return nil
        }
        if maxWidth > 0 && f.image.width > maxWidth {
            return nil
        }
        return f
    }
}

let captureFallback = CaptureFallbackState()
let captureGate = DispatchSemaphore(value: 1)
let captureBgColor = CGColor(srgbRed: 0.098, green: 0.094, blue: 0.090, alpha: 1.0)

struct ImageStats {
    let width: Int
    let height: Int
    let minLuma: Int
    let maxLuma: Int
    let meanLuma: Int
    let maxAlpha: Int
    let isBlank: Bool

    func asDict() -> [String: Any] {
        return [
            "width": width,
            "height": height,
            "minLuma": minLuma,
            "maxLuma": maxLuma,
            "meanLuma": meanLuma,
            "maxAlpha": maxAlpha,
            "isBlank": isBlank,
        ]
    }
}

func analyzeImageStats(_ img: CGImage) -> ImageStats {
    let w = img.width
    let h = img.height
    if w < 8 || h < 8 {
        return ImageStats(width: w, height: h, minLuma: 0, maxLuma: 0, meanLuma: 0, maxAlpha: 0, isBlank: true)
    }
    let sw = 32
    let sh = 32
    var buf = [UInt8](repeating: 0, count: sw * sh * 4)
    let cs = CGColorSpace(name: CGColorSpace.sRGB) ?? CGColorSpaceCreateDeviceRGB()
    let drawn = buf.withUnsafeMutableBytes { raw -> Bool in
        guard let ptr = raw.baseAddress,
              let ctx = CGContext(
                  data: ptr, width: sw, height: sh,
                  bitsPerComponent: 8, bytesPerRow: sw * 4,
                  space: cs, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
              ) else { return false }
        ctx.interpolationQuality = .low
        ctx.clear(CGRect(x: 0, y: 0, width: sw, height: sh))
        ctx.draw(img, in: CGRect(x: 0, y: 0, width: sw, height: sh))
        return true
    }
    guard drawn else {
        return ImageStats(width: w, height: h, minLuma: 0, maxLuma: 255, meanLuma: 128, maxAlpha: 255, isBlank: false)
    }
    var minL = 255
    var maxL = 0
    var sumL = 0
    var maxA = 0
    let count = sw * sh
    for i in 0..<count {
        let base = i * 4
        let r = Int(buf[base])
        let g = Int(buf[base + 1])
        let b = Int(buf[base + 2])
        let a = Int(buf[base + 3])
        if a > maxA { maxA = a }
        let luma = (r * 77 + g * 150 + b * 29) >> 8
        if luma < minL { minL = luma }
        if luma > maxL { maxL = luma }
        sumL += luma
    }
    let meanL = sumL / max(1, count)
    let blank = (maxA < 8) || ((maxL - minL) <= 4)
    return ImageStats(width: w, height: h, minLuma: minL, maxLuma: maxL, meanLuma: meanL, maxAlpha: maxA, isBlank: blank)
}

func flattenOpaqueRGB(_ img: CGImage) -> CGImage {
    let w = img.width
    let h = img.height
    guard w > 0 && h > 0 else { return img }
    let cs = CGColorSpace(name: CGColorSpace.sRGB) ?? CGColorSpaceCreateDeviceRGB()
    guard let ctx = CGContext(
        data: nil, width: w, height: h,
        bitsPerComponent: 8, bytesPerRow: 0,
        space: cs, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue
    ) else { return img }
    ctx.setFillColor(red: 0.098, green: 0.094, blue: 0.090, alpha: 1.0)
    ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
    return ctx.makeImage() ?? img
}

func overlayVisibilityForState(_ state: String) -> String {
    if state == "visible_background" || state == "other_space" || state == "fullscreen_other_space" {
        return "occluded"
    }
    if state == "minimized" { return "minimized" }
    return "visible"
}

func resizeCGImage(_ img: CGImage, targetWidth: Int, targetHeight: Int, quality: CGInterpolationQuality = .high) -> CGImage {
    guard targetWidth > 0 && targetHeight > 0 else { return img }
    if img.width == targetWidth && img.height == targetHeight { return img }
    let cs = CGColorSpace(name: CGColorSpace.sRGB) ?? CGColorSpaceCreateDeviceRGB()
    guard let ctx = CGContext(
        data: nil, width: targetWidth, height: targetHeight,
        bitsPerComponent: 8, bytesPerRow: 0,
        space: cs, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue
    ) else { return img }
    ctx.setFillColor(red: 0.098, green: 0.094, blue: 0.090, alpha: 1.0)
    ctx.fill(CGRect(x: 0, y: 0, width: targetWidth, height: targetHeight))
    ctx.interpolationQuality = quality
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: targetWidth, height: targetHeight))
    return ctx.makeImage() ?? img
}

func scaleCGImage(_ img: CGImage, maxWidth: Int) -> CGImage {
    guard maxWidth > 0 && img.width > maxWidth else { return img }
    let ratio = Double(maxWidth) / Double(img.width)
    let targetW = maxWidth
    let targetH = max(1, Int((Double(img.height) * ratio).rounded()))
    return resizeCGImage(img, targetWidth: targetW, targetHeight: targetH, quality: .medium)
}

func normalizeCaptureImage(_ img: CGImage, zoomScale: Double?, maxLongEdge: Int) -> CGImage {
    var targetW = Double(img.width)
    var targetH = Double(img.height)
    if let zs = zoomScale, zs.isFinite && zs > 1.05 {
        let clampedZoom = min(3.0, zs)
        targetW *= clampedZoom
        targetH *= clampedZoom
    }
    let longEdge = max(targetW, targetH)
    if maxLongEdge > 0 && longEdge > Double(maxLongEdge) {
        let ratio = Double(maxLongEdge) / longEdge
        targetW *= ratio
        targetH *= ratio
    }
    let finalW = max(1, Int(targetW.rounded()))
    let finalH = max(1, Int(targetH.rounded()))
    if finalW == img.width && finalH == img.height {
        return img
    }
    return resizeCGImage(img, targetWidth: finalW, targetHeight: finalH, quality: .high)
}

func resolveMaxLongEdge(_ params: [String: Any]) -> Int {
    if let explicit = paramInt(params, "max_long_edge") {
        return max(0, explicit)
    }
    if let envStr = ProcessInfo.processInfo.environment["HARNESS_DESKTOP_MAX_IMAGE_EDGE"],
       let parsed = Int(envStr.trimmingCharacters(in: .whitespacesAndNewlines)) {
        return max(0, parsed)
    }
    return 1568
}

func resolveImageFormat(_ params: [String: Any]) -> String {
    let raw = (params["image_format"] as? String)
        ?? ProcessInfo.processInfo.environment["HARNESS_DESKTOP_IMAGE_FORMAT"]
        ?? "jpeg"
    let norm = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if norm == "png" { return "png" }
    return "jpeg"
}

func captureWindowViaScreencaptureCLI(windowNumber: UInt32, maxWidth: Int = 0, windowBounds: [Int]? = nil) -> (CGImage?, String?) {
    let tmpPath = (NSTemporaryDirectory() as NSString).appendingPathComponent("modot-win-\(windowNumber)-\(UUID().uuidString).png")
    defer { try? FileManager.default.removeItem(atPath: tmpPath) }

    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    // -x silent, -o omit window shadow, -l<windowID> (no space per macOS manpage).
    proc.arguments = ["-x", "-o", "-l\(windowNumber)", tmpPath]
    proc.standardOutput = FileHandle.nullDevice
    let errPipe = Pipe()
    proc.standardError = errPipe
    defer {
        try? errPipe.fileHandleForReading.close()
        try? errPipe.fileHandleForWriting.close()
    }

    let doneSem = DispatchSemaphore(value: 0)
    proc.terminationHandler = { _ in doneSem.signal() }
    do {
        try proc.run()
    } catch {
        return (nil, "screencapture_cli_launch_failed: \(error.localizedDescription)")
    }
    if doneSem.wait(timeout: .now() + 4.0) == .timedOut {
        proc.terminate()
        return (nil, "screencapture_cli_timeout")
    }
    guard proc.terminationStatus == 0 else {
        let errRaw = errPipe.fileHandleForReading.readDataToEndOfFile()
        let errTxt = (String(data: errRaw, encoding: .utf8) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let suffix = errTxt.isEmpty ? "" : ": \(String(errTxt.prefix(160)))"
        return (nil, "screencapture_cli_exit_\(proc.terminationStatus)\(suffix)")
    }
    let fileUrl = URL(fileURLWithPath: tmpPath)
    guard let src = CGImageSourceCreateWithURL(fileUrl as CFURL, nil),
          let rawImg = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        return (nil, "screencapture_cli_decode_failed")
    }
    // Enforce per-display backing scale cap so mixed-DPI setups (e.g. 2x Retina + 1x external) never over-sample 1x windows.
    var effectiveMaxW = maxWidth
    let refRect: CGRect?
    if let b = windowBounds, b.count >= 4, b[2] > 0, b[3] > 0 {
        refRect = CGRect(x: CGFloat(b[0]), y: CGFloat(b[1]), width: CGFloat(b[2]), height: CGFloat(b[3]))
    } else {
        refRect = lookupWindowBoundsCG(windowNumber)
    }
    if let rect = refRect, rect.size.width > 0 {
        let displayScale = Double(backingScaleFactor(forWindowBounds: rect))
        let expectedPixelW = max(1, Int((Double(rect.size.width) * displayScale).rounded()))
        if rawImg.width > expectedPixelW + 4 {
            effectiveMaxW = (effectiveMaxW > 0) ? min(effectiveMaxW, expectedPixelW) : expectedPixelW
        }
    }
    return (scaleCGImage(rawImg, maxWidth: effectiveMaxW), nil)
}

func captureWindowViaSelfSubprocess(windowNumber: UInt32, maxWidth: Int = 0) -> (CGImage?, String?) {
    let rawExe = CommandLine.arguments.first ?? ""
    let exePath = URL(fileURLWithPath: rawExe).resolvingSymlinksInPath().path
    guard !exePath.isEmpty && FileManager.default.isExecutableFile(atPath: exePath) else {
        return (nil, "isolated_sck_missing_binary")
    }
    let tmpPath = (NSTemporaryDirectory() as NSString).appendingPathComponent("modot-sck-\(windowNumber)-\(UUID().uuidString).png")
    defer { try? FileManager.default.removeItem(atPath: tmpPath) }

    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: exePath)
    proc.arguments = ["--capture-window", String(windowNumber), String(maxWidth), tmpPath]
    proc.standardOutput = FileHandle.nullDevice
    let errPipe = Pipe()
    proc.standardError = errPipe
    defer {
        try? errPipe.fileHandleForReading.close()
        try? errPipe.fileHandleForWriting.close()
    }

    let doneSem = DispatchSemaphore(value: 0)
    proc.terminationHandler = { _ in doneSem.signal() }
    do {
        try proc.run()
    } catch {
        return (nil, "isolated_sck_launch_failed: \(error.localizedDescription)")
    }
    if doneSem.wait(timeout: .now() + 5.5) == .timedOut {
        proc.terminate()
        return (nil, "screen_capture_timeout(isolated_subprocess)")
    }
    guard proc.terminationStatus == 0 else {
        let errRaw = errPipe.fileHandleForReading.readDataToEndOfFile()
        let errTxt = (String(data: errRaw, encoding: .utf8) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return (nil, errTxt.isEmpty ? "isolated_sck_exit_\(proc.terminationStatus)" : String(errTxt.prefix(200)))
    }
    let fileUrl = URL(fileURLWithPath: tmpPath)
    guard let src = CGImageSourceCreateWithURL(fileUrl as CFURL, nil),
          let rawImg = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        return (nil, "isolated_sck_decode_failed")
    }
    return (scaleCGImage(rawImg, maxWidth: maxWidth), nil)
}

func captureWindowViaScreenCaptureKit(windowNumber: UInt32, maxWidth: Int = 0, timeoutSeconds: TimeInterval = 4.0) -> (CGImage?, String?) {
    let sem = DispatchSemaphore(value: 0)
    var captured: CGImage? = nil
    var errMsg: String? = nil
    var stage = "sc_shareable_content"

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
        let scale = Double(backingScaleFactor(forWindowBounds: scWin.frame))
        var targetW = max(1, Int((srcW * scale).rounded()))
        var targetH = max(1, Int((srcH * scale).rounded()))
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
        cfg.backgroundColor = captureBgColor
        stage = "sc_screenshot_manager"

        SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg) { cgImg, capErr in
            if let capErr = capErr {
                errMsg = "screen_capture_failed: \(capErr.localizedDescription)"
            } else if let cgImg = cgImg {
                captured = cgImg
            } else {
                errMsg = "screen_capture_empty"
            }
            stage = "done"
            sem.signal()
        }
    }

    if sem.wait(timeout: .now() + timeoutSeconds) == .timedOut {
        return (nil, "screen_capture_timeout(\(stage))")
    }
    return (captured, errMsg)
}

// MARK: - Persistent Single-Window SCStream Manager (Codex-Style Live Frame Pump)

final class WindowStreamOutput: NSObject, SCStreamOutput, SCStreamDelegate {
    let windowNumber: UInt32
    let onFrame: (CGImage) -> Void
    let onStop: (Error?) -> Void
    private let ciContext = CIContext(options: [.useSoftwareRenderer: false])

    init(windowNumber: UInt32, onFrame: @escaping (CGImage) -> Void, onStop: @escaping (Error?) -> Void) {
        self.windowNumber = windowNumber
        self.onFrame = onFrame
        self.onStop = onStop
        super.init()
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen else { return }
        guard CMSampleBufferIsValid(sampleBuffer) else { return }
        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        let ciImage = CIImage(cvPixelBuffer: pixelBuffer)
        guard ciImage.extent.width >= 8 && ciImage.extent.height >= 8 else { return }
        if let cgImage = ciContext.createCGImage(ciImage, from: ciImage.extent) {
            onFrame(cgImage)
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        onStop(error)
    }
}

final class WindowStreamSlot {
    let windowNumber: UInt32
    let stream: SCStream
    let output: WindowStreamOutput
    let sampleQueue: DispatchQueue
    let backingScale: Double
    let frameWidth: Int
    let frameHeight: Int
    let lock = NSLock()
    var latestImage: CGImage? = nil
    var latestStats: ImageStats? = nil
    var latestFrameAt: Date? = nil
    var lastAccessedAt: Date = Date()
    var stopped: Bool = false
    var stopError: String? = nil
    var frameSeq: Int = 0
    var waiters: [DispatchSemaphore] = []

    init(
        windowNumber: UInt32,
        stream: SCStream,
        output: WindowStreamOutput,
        sampleQueue: DispatchQueue,
        backingScale: Double,
        frameWidth: Int,
        frameHeight: Int
    ) {
        self.windowNumber = windowNumber
        self.stream = stream
        self.output = output
        self.sampleQueue = sampleQueue
        self.backingScale = backingScale
        self.frameWidth = frameWidth
        self.frameHeight = frameHeight
    }

    func publishFrame(_ img: CGImage) {
        let st = analyzeImageStats(img)
        if st.isBlank { return }
        lock.lock()
        latestImage = img
        latestStats = st
        latestFrameAt = Date()
        frameSeq += 1
        let pending = waiters
        waiters.removeAll()
        lock.unlock()
        for sem in pending { sem.signal() }
    }

    func markStopped(_ err: Error?) {
        lock.lock()
        stopped = true
        stopError = err?.localizedDescription
        let pending = waiters
        waiters.removeAll()
        lock.unlock()
        for sem in pending { sem.signal() }
    }

    func snapshot() -> (CGImage?, ImageStats?, Date?, Int, Bool, String?) {
        lock.lock()
        defer { lock.unlock() }
        lastAccessedAt = Date()
        return (latestImage, latestStats, latestFrameAt, frameSeq, stopped, stopError)
    }

    func waitForFrame(afterSeq: Int, timeoutSeconds: TimeInterval) -> (CGImage?, ImageStats?, Date?, Bool, String?) {
        lock.lock()
        lastAccessedAt = Date()
        if frameSeq > afterSeq, let img = latestImage, let st = latestStats {
            let at = latestFrameAt
            let isStopped = stopped
            let err = stopError
            lock.unlock()
            return (img, st, at, isStopped, err)
        }
        if stopped {
            let err = stopError
            lock.unlock()
            return (nil, nil, nil, true, err)
        }
        let sem = DispatchSemaphore(value: 0)
        waiters.append(sem)
        lock.unlock()

        _ = sem.wait(timeout: .now() + timeoutSeconds)
        lock.lock()
        lastAccessedAt = Date()
        let img = latestImage
        let st = latestStats
        let at = latestFrameAt
        let isStopped = stopped
        let err = stopError
        lock.unlock()
        return (img, st, at, isStopped, err)
    }
}

final class WindowStreamManager {
    private let lock = NSLock()
    private let startLock = NSLock()
    private var slots: [UInt32: WindowStreamSlot] = [:]
    private let maxActiveStreams = 2

    func stopWindow(_ windowNumber: UInt32) {
        lock.lock()
        let removed = slots.removeValue(forKey: windowNumber)
        lock.unlock()
        if let slot = removed {
            slot.markStopped(nil)
            slot.stream.stopCapture { _ in }
        }
    }

    func stopAll() {
        lock.lock()
        let all = Array(slots.values)
        slots.removeAll()
        lock.unlock()
        for slot in all {
            slot.markStopped(nil)
            slot.stream.stopCapture { _ in }
        }
    }

    private func pruneIdleLocked(maxIdleSeconds: TimeInterval = 25.0) -> [WindowStreamSlot] {
        let now = Date()
        var evicted: [WindowStreamSlot] = []
        for (wid, slot) in slots {
            slot.lock.lock()
            let idle = now.timeIntervalSince(slot.lastAccessedAt)
            let isStopped = slot.stopped
            slot.lock.unlock()
            if isStopped || idle > maxIdleSeconds {
                if let r = slots.removeValue(forKey: wid) {
                    evicted.append(r)
                }
            }
        }
        return evicted
    }

    private func isSlotGeometryCompatible(_ slot: WindowStreamSlot, windowBounds: [Int]?, expectedScale: Double?) -> Bool {
        if let curScale = expectedScale, abs(curScale - slot.backingScale) > 0.05 {
            return false
        }
        guard let b = windowBounds, b.count >= 4, b[2] > 0, b[3] > 0 else { return true }
        if abs(b[2] - slot.frameWidth) > 8 || abs(b[3] - slot.frameHeight) > 8 { return false }
        return true
    }

    private func ensureStream(windowNumber: UInt32, timeoutSeconds: TimeInterval, windowBounds: [Int]? = nil) -> (WindowStreamSlot?, String?) {
        // Resolve per-display backing scale BEFORE acquiring lock/startLock to avoid AB-BA deadlock with main-thread stopAll().
        let expectedScale: Double?
        if let b = windowBounds, b.count >= 4, b[2] > 0, b[3] > 0 {
            expectedScale = Double(backingScaleFactor(forBounds: b))
        } else {
            expectedScale = nil
        }

        lock.lock()
        var evicted = pruneIdleLocked()
        if let existing = slots[windowNumber] {
            let (_, _, _, _, isStopped, _) = existing.snapshot()
            if !isStopped && isSlotGeometryCompatible(existing, windowBounds: windowBounds, expectedScale: expectedScale) {
                lock.unlock()
                for s in evicted { s.stream.stopCapture { _ in } }
                return (existing, nil)
            }
            if let removed = slots.removeValue(forKey: windowNumber) {
                evicted.append(removed)
            }
        }
        lock.unlock()
        for s in evicted {
            s.markStopped(nil)
            s.stream.stopCapture { _ in }
        }

        // Serialize cold stream creation so concurrent observe/monitor calls never spawn duplicate SCStreams.
        startLock.lock()
        defer { startLock.unlock() }

        lock.lock()
        var staleSlots: [WindowStreamSlot] = []
        if let existing = slots[windowNumber] {
            let (_, _, _, _, isStopped, _) = existing.snapshot()
            if !isStopped && isSlotGeometryCompatible(existing, windowBounds: windowBounds, expectedScale: expectedScale) {
                lock.unlock()
                return (existing, nil)
            }
            if let removed = slots.removeValue(forKey: windowNumber) {
                staleSlots.append(removed)
            }
        }
        var overflow: [WindowStreamSlot] = staleSlots
        while slots.count >= maxActiveStreams {
            var oldestWid: UInt32? = nil
            var oldestAt = Date.distantFuture
            for (wid, slot) in slots {
                slot.lock.lock()
                let at = slot.lastAccessedAt
                slot.lock.unlock()
                if at < oldestAt {
                    oldestAt = at
                    oldestWid = wid
                }
            }
            if let wid = oldestWid, let r = slots.removeValue(forKey: wid) {
                overflow.append(r)
            } else {
                break
            }
        }
        lock.unlock()
        for s in overflow {
            s.markStopped(nil)
            s.stream.stopCapture { _ in }
        }

        let contentSem = DispatchSemaphore(value: 0)
        var targetWin: SCWindow? = nil
        var contentErr: String? = nil
        SCShareableContent.getExcludingDesktopWindows(false, onScreenWindowsOnly: false) { content, error in
            if let error = error {
                contentErr = "screen_capture_content_error: \(error.localizedDescription)"
            } else if let found = content?.windows.first(where: { $0.windowID == CGWindowID(windowNumber) }) {
                targetWin = found
            } else {
                contentErr = "window_not_capturable"
            }
            contentSem.signal()
        }
        if contentSem.wait(timeout: .now() + min(3.0, timeoutSeconds)) == .timedOut {
            return (nil, "screen_capture_timeout(sc_shareable_content)")
        }
        guard let scWin = targetWin else {
            return (nil, contentErr ?? "window_not_capturable")
        }

        let filter = SCContentFilter(desktopIndependentWindow: scWin)
        let cfg = SCStreamConfiguration()
        let srcW = max(1.0, Double(scWin.frame.width))
        let srcH = max(1.0, Double(scWin.frame.height))
        let scale = Double(backingScaleFactor(forWindowBounds: scWin.frame))
        cfg.width = max(16, Int((srcW * scale).rounded()))
        cfg.height = max(16, Int((srcH * scale).rounded()))
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: 4)
        cfg.queueDepth = 3
        cfg.showsCursor = false
        cfg.capturesAudio = false
        cfg.scalesToFit = true
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.backgroundColor = captureBgColor

        let sampleQueue = DispatchQueue(label: "org.modot.macdesktop.scstream.\(windowNumber)")
        weak var weakSlot: WindowStreamSlot? = nil
        let output = WindowStreamOutput(
            windowNumber: windowNumber,
            onFrame: { img in
                weakSlot?.publishFrame(img)
            },
            onStop: { err in
                weakSlot?.markStopped(err)
            }
        )
        let stream = SCStream(filter: filter, configuration: cfg, delegate: output)
        do {
            try stream.addStreamOutput(output, type: .screen, sampleHandlerQueue: sampleQueue)
        } catch {
            return (nil, "sc_stream_add_output_failed: \(error.localizedDescription)")
        }

        let slot = WindowStreamSlot(
            windowNumber: windowNumber,
            stream: stream,
            output: output,
            sampleQueue: sampleQueue,
            backingScale: scale,
            frameWidth: Int(srcW.rounded()),
            frameHeight: Int(srcH.rounded())
        )
        weakSlot = slot

        let startSem = DispatchSemaphore(value: 0)
        var startErr: String? = nil
        stream.startCapture { err in
            if let err = err {
                startErr = "sc_stream_start_failed: \(err.localizedDescription)"
            }
            startSem.signal()
        }
        if startSem.wait(timeout: .now() + min(3.0, timeoutSeconds)) == .timedOut {
            stream.stopCapture { _ in }
            return (nil, "screen_capture_timeout(sc_stream_start)")
        }
        if let err = startErr {
            return (nil, err)
        }

        lock.lock()
        slots[windowNumber] = slot
        lock.unlock()
        return (slot, nil)
    }

    func captureWindow(
        windowNumber: UInt32,
        maxWidth: Int,
        preferFresh: Bool,
        minCapturedAt: Date? = nil,
        timeoutSeconds: TimeInterval,
        windowBounds: [Int]? = nil
    ) -> (CGImage?, String?, ImageStats?) {
        let (slotOpt, err) = ensureStream(windowNumber: windowNumber, timeoutSeconds: timeoutSeconds, windowBounds: windowBounds)
        guard let slot = slotOpt else {
            return (nil, err, nil)
        }
        let (existingImg, existingStats, existingAt, seq, isStopped, stopErr) = slot.snapshot()
        if !isStopped, let img = existingImg, let st = existingStats, let at = existingAt {
            let meetsMinTime = (minCapturedAt == nil) || (at >= minCapturedAt!)
            let age = Date().timeIntervalSince(at)
            if meetsMinTime && (!preferFresh || age <= 0.35) {
                let finalImg = scaleCGImage(img, maxWidth: maxWidth)
                return (finalImg, nil, maxWidth > 0 && finalImg.width != img.width ? analyzeImageStats(finalImg) : st)
            }
            // Wait for a strictly newer 4fps frame when caller wants a fresh or post-action view.
            let waitBudget: TimeInterval = (minCapturedAt != nil) ? 0.55 : 0.35
            let (nextImg, nextStats, nextAt, _, _) = slot.waitForFrame(afterSeq: seq, timeoutSeconds: waitBudget)
            if let ni = nextImg, let ns = nextStats {
                if minCapturedAt == nil || (nextAt != nil && nextAt! >= minCapturedAt!) {
                    let finalImg = scaleCGImage(ni, maxWidth: maxWidth)
                    return (finalImg, nil, maxWidth > 0 && finalImg.width != ni.width ? analyzeImageStats(finalImg) : ns)
                }
            }
            if minCapturedAt != nil {
                // Fall back to one-shot SCScreenshotManager so post-action visual diff always sees an up-to-date frame.
                return (nil, "sc_stream_no_new_frame", nil)
            }
            if age <= 2.5 {
                let finalImg = scaleCGImage(img, maxWidth: maxWidth)
                return (finalImg, nil, maxWidth > 0 && finalImg.width != img.width ? analyzeImageStats(finalImg) : st)
            }
        }
        if isStopped {
            stopWindow(windowNumber)
            return (nil, stopErr ?? "sc_stream_stopped", nil)
        }
        let (firstImg, firstStats, _, didStop, didErr) = slot.waitForFrame(afterSeq: 0, timeoutSeconds: min(2.5, timeoutSeconds))
        if let fi = firstImg, let fs = firstStats {
            let finalImg = scaleCGImage(fi, maxWidth: maxWidth)
            return (finalImg, nil, maxWidth > 0 && finalImg.width != fi.width ? analyzeImageStats(finalImg) : fs)
        }
        if didStop {
            stopWindow(windowNumber)
            return (nil, didErr ?? "sc_stream_stopped", nil)
        }
        return (nil, "screen_capture_timeout(sc_stream_first_frame)", nil)
    }
}

let streamManager = WindowStreamManager()

func captureWindowCGImage(
    windowNumber: UInt32,
    maxWidth: Int = 0,
    timeoutSeconds: TimeInterval = 4.0,
    nonBlocking: Bool = false,
    allowRecentCache: Bool = false,
    minCapturedAt: Date? = nil,
    windowBounds: [Int]? = nil
) -> (CGImage?, String?, String, ImageStats?) {
    guard CGPreflightScreenCaptureAccess() else {
        return (nil, "screen_recording_permission_required", "none", nil)
    }
    // 1. Primary path (Codex-style): persistent single-window SCStream live frame pump.
    //    For live monitor reads (allowRecentCache=true), read straight from the active stream slot (<1ms, zero lock contention).
    let (streamImg, streamErr, streamStats) = streamManager.captureWindow(
        windowNumber: windowNumber,
        maxWidth: maxWidth,
        preferFresh: !allowRecentCache,
        minCapturedAt: minCapturedAt,
        timeoutSeconds: timeoutSeconds,
        windowBounds: windowBounds
    )
    if let img = streamImg, let st = streamStats, !st.isBlank {
        captureFallback.saveFrame(windowNumber: windowNumber, maxWidth: maxWidth, image: img, engine: "sc_stream_live", stats: st)
        return (img, nil, "sc_stream_live", st)
    }

    if allowRecentCache && minCapturedAt == nil, let cached = captureFallback.recentFrame(windowNumber: windowNumber, maxWidth: maxWidth, maxAge: 0.40) {
        return (cached.image, nil, cached.engine, cached.stats)
    }
    if nonBlocking {
        if captureGate.wait(timeout: .now()) != .success {
            return (nil, "capture_busy", "none", nil)
        }
    } else {
        captureGate.wait()
    }
    defer { captureGate.signal() }

    func trySck() -> (CGImage?, String?, ImageStats?) {
        let (img, err) = captureWindowViaScreenCaptureKit(windowNumber: windowNumber, maxWidth: maxWidth, timeoutSeconds: timeoutSeconds)
        guard let cg = img else { return (nil, err, nil) }
        return (cg, nil, analyzeImageStats(cg))
    }

    func tryCli() -> (CGImage?, String?, ImageStats?) {
        let (img, err) = captureWindowViaScreencaptureCLI(windowNumber: windowNumber, maxWidth: maxWidth, windowBounds: windowBounds)
        guard let cg = img else { return (nil, err, nil) }
        return (cg, nil, analyzeImageStats(cg))
    }

    var blankStats: ImageStats? = streamStats
    var primaryErr: String? = streamErr

    // 2. Fallback: in-process one-shot SCScreenshotManager (runs inside Modot.app main PID when loaded as dylib).
    let (sckImg, sckErr, sckStats) = trySck()
    if let img = sckImg, let st = sckStats, !st.isBlank {
        captureFallback.saveFrame(windowNumber: windowNumber, maxWidth: maxWidth, image: img, engine: "screen_capture_kit", stats: st)
        return (img, nil, "screen_capture_kit", st)
    }
    if blankStats == nil, let st = sckStats { blankStats = st }
    if primaryErr == nil { primaryErr = sckErr }

    #if !MODOT_DYLIB
    // 3. CLI-only fallback: isolated self-subprocess (never invoked from in-process Electron dylib!).
    let (isoImg, isoErr, isoStats) = { () -> (CGImage?, String?, ImageStats?) in
        let (img, err) = captureWindowViaSelfSubprocess(windowNumber: windowNumber, maxWidth: maxWidth)
        guard let cg = img else { return (nil, err, nil) }
        return (cg, nil, analyzeImageStats(cg))
    }()
    if let img = isoImg, let st = isoStats, !st.isBlank {
        captureFallback.saveFrame(windowNumber: windowNumber, maxWidth: maxWidth, image: img, engine: "screen_capture_kit_isolated", stats: st)
        return (img, nil, "screen_capture_kit_isolated", st)
    }
    if blankStats == nil, let st = isoStats { blankStats = st }
    if primaryErr == nil { primaryErr = isoErr }
    #endif

    // 4. Last resort: screencapture -x -o -l<wid>, ONLY accepted when non-blank (occluded windows often yield maxAlpha==0 transparent PNGs).
    let (cliImg, cliErr, cliStats) = tryCli()
    if let img = cliImg, let st = cliStats, !st.isBlank {
        captureFallback.saveFrame(windowNumber: windowNumber, maxWidth: maxWidth, image: img, engine: "screencapture_window", stats: st)
        return (img, nil, "screencapture_window", st)
    }
    if blankStats == nil, let st = cliStats { blankStats = st }
    let finalErr = primaryErr ?? cliErr ?? (blankStats != nil ? "capture_blank_frame" : "screen_capture_failed")
    return (nil, finalErr, "none", blankStats)
}

func encodeImage(_ cgImage: CGImage, jpegQuality: Double? = nil) -> (Data, String)? {
    let data = NSMutableData()
    let uti: CFString = (jpegQuality != nil) ? (UTType.jpeg.identifier as CFString) : (UTType.png.identifier as CFString)
    let mime = (jpegQuality != nil) ? "image/jpeg" : "image/png"
    let sourceImage = (jpegQuality != nil) ? flattenOpaqueRGB(cgImage) : cgImage
    guard let dest = CGImageDestinationCreateWithData(data, uti, 1, nil) else { return nil }
    var props: [CFString: Any] = [:]
    if let q = jpegQuality {
        props[kCGImageDestinationLossyCompressionQuality] = q
    }
    CGImageDestinationAddImage(dest, sourceImage, props as CFDictionary)
    guard CGImageDestinationFinalize(dest) else { return nil }
    return (data as Data, mime)
}

func encodeNormalizedImage(_ cgImage: CGImage, format: String, jpegQuality: Double = 0.82) -> (Data, String, String)? {
    let fmt = format.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if fmt == "jpeg" || fmt == "jpg" {
        let opaque = flattenOpaqueRGB(cgImage)
        let rep = NSBitmapImageRep(cgImage: opaque)
        if let jpgData = rep.representation(using: .jpeg, properties: [.compressionFactor: NSNumber(value: jpegQuality)]) {
            return (jpgData, "image/jpeg", "JPEG")
        }
        if let (jpgData, mime) = encodeImage(opaque, jpegQuality: jpegQuality) {
            return (jpgData, mime, "JPEG")
        }
    }
    if let (pngData, mime) = encodeImage(cgImage, jpegQuality: nil) {
        return (pngData, mime, "PNG")
    }
    return nil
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

let visionLock = NSLock()

func makeVisionWarmupImage() -> CGImage? {
    let w = 16
    let h = 16
    let colorSpace = CGColorSpaceCreateDeviceGray()
    guard let ctx = CGContext(
        data: nil, width: w, height: h,
        bitsPerComponent: 8, bytesPerRow: w,
        space: colorSpace, bitmapInfo: CGImageAlphaInfo.none.rawValue
    ) else { return nil }
    ctx.setFillColor(gray: 1.0, alpha: 1.0)
    ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
    return ctx.makeImage()
}

func performVisionOCR(
    _ cgImage: CGImage,
    accurate: Bool = true,
    languageCorrection: Bool = true
) -> ([VNRecognizedTextObservation], String?) {
    visionLock.lock()
    defer { visionLock.unlock() }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = accurate ? .accurate : .fast
    request.usesLanguageCorrection = languageCorrection
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    request.minimumTextHeight = 0.0
    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        return ([], error.localizedDescription)
    }
    return (request.results ?? [], nil)
}

func warmVisionOCRAsync() {
    guard CGPreflightScreenCaptureAccess() else { return }
    DispatchQueue.global(qos: .utility).async {
        autoreleasepool {
            guard let img = makeVisionWarmupImage() else { return }
            _ = performVisionOCR(img)
        }
    }
}

func visionBoxToWindowBounds(_ box: CGRect, originX: Double, originY: Double, refW: Double, refH: Double) -> ([Int], [Int]) {
    let bx = Int((originX + Double(box.origin.x) * refW).rounded())
    let by = Int((originY + (1.0 - Double(box.origin.y) - Double(box.size.height)) * refH).rounded())
    let bw = max(1, Int((Double(box.size.width) * refW).rounded()))
    let bh = max(1, Int((Double(box.size.height) * refH).rounded()))
    return ([bx, by, bw, bh], [bx + bw / 2, by + bh / 2])
}

func observationsToOCRLines(
    _ observations: [VNRecognizedTextObservation],
    originX: Double,
    originY: Double,
    refW: Double,
    refH: Double,
    subQuery: String? = nil
) -> ([[String: Any]], String) {
    guard !observations.isEmpty else { return ([], "") }
    var lines: [[String: Any]] = []
    let trimmedQuery = (subQuery ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    for obs in observations {
        guard let cand = obs.topCandidates(1).first else { continue }
        let rawCand = cand.string
        let text = rawCand.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.isEmpty { continue }
        var box = obs.boundingBox
        // When searching for a shorter token inside a merged row (e.g. "5" inside "4 5 6"), refine click box to the token itself.
        // Swift 5 SE-0230 flattens `try?` over `throws -> VNRectangleObservation?` into a single `VNRectangleObservation?`.
        if !trimmedQuery.isEmpty && text.count > trimmedQuery.count,
           let range = rawCand.range(of: trimmedQuery, options: .caseInsensitive),
           let subRect = try? cand.boundingBox(for: range) {
            let subBox = subRect.boundingBox
            if subBox.width > 0.001 && subBox.height > 0.001 {
                box = subBox
            }
        }
        let (bounds, center) = visionBoxToWindowBounds(box, originX: originX, originY: originY, refW: refW, refH: refH)
        lines.append([
            "text": text,
            "bounds": bounds,
            "center": center,
            "confidence": Double((Double(cand.confidence) * 1000.0).rounded() / 1000.0),
        ])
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

func runVisionOCR(
    _ cgImage: CGImage,
    originX: Double,
    originY: Double,
    refW: Double,
    refH: Double,
    subQuery: String? = nil
) -> ([[String: Any]], String, String?, Int) {
    var passes = 1
    let (obs1, err1) = performVisionOCR(cgImage, accurate: true, languageCorrection: true)
    var (lines, joined) = observationsToOCRLines(obs1, originX: originX, originY: originY, refW: refW, refH: refH, subQuery: subQuery)
    var lastErr = err1
    if !lines.isEmpty {
        return (lines, joined, lastErr, passes)
    }
    // Retry on normalized 8-bit opaque sRGB with language correction disabled (fixes 16-bit Display P3 / isolated digit drops).
    passes += 1
    let flatImg = flattenOpaqueRGB(cgImage)
    let (obs2, err2) = performVisionOCR(flatImg, accurate: true, languageCorrection: false)
    (lines, joined) = observationsToOCRLines(obs2, originX: originX, originY: originY, refW: refW, refH: refH, subQuery: subQuery)
    if err2 != nil { lastErr = err2 }
    if !lines.isEmpty {
        return (lines, joined, lastErr, passes)
    }
    // Final fallback pass with fast recognizer in case accurate model returned empty on stylized UI glyphs.
    passes += 1
    let (obs3, err3) = performVisionOCR(flatImg, accurate: false, languageCorrection: false)
    (lines, joined) = observationsToOCRLines(obs3, originX: originX, originY: originY, refW: refW, refH: refH, subQuery: subQuery)
    if err3 != nil { lastErr = err3 }
    return (lines, joined, lastErr, passes)
}

func normalizeRegionBounds(_ reg: [Int], winBounds: [Int]) -> [Int] {
    guard reg.count == 4 && winBounds.count == 4 else { return reg }
    // If caller passed screen-absolute coords instead of window-relative coords, convert safely.
    if reg[0] >= winBounds[0] && reg[1] >= winBounds[1] && (reg[0] >= winBounds[2] || reg[1] >= winBounds[3]) {
        let rx = reg[0] - winBounds[0]
        let ry = reg[1] - winBounds[1]
        if rx >= 0 && ry >= 0 && rx < winBounds[2] && ry < winBounds[3] {
            return [rx, ry, reg[2], reg[3]]
        }
    }
    return reg
}

// MARK: - Observe & Capture Frame Handlers (M4.1)

func handleCaptureFrame(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = paramInt(params, "pid"), let winNum = paramInt(params, "windowNumber") else {
        return ["ok": false, "errorCode": "invalid_target", "error": "缺少目标窗口标识"]
    }
    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    let maxWidth = paramInt(params, "max_width") ?? 784
    guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
        streamManager.stopWindow(windowNumber)
        return ["ok": false, "errorCode": "window_closed", "error": "目标窗口已关闭"]
    }
    let (cgImg, capErr, capEngine, imgStats) = captureWindowCGImage(
        windowNumber: windowNumber,
        maxWidth: maxWidth,
        timeoutSeconds: 3.0,
        nonBlocking: true,
        allowRecentCache: true,
        windowBounds: row.bounds
    )
    if capErr == "capture_busy" {
        return [
            "ok": false,
            "busy": true,
            "errorCode": "capture_busy",
            "windowState": row.state,
            "overlayVisibility": overlayVisibilityForState(row.state),
            "windowBounds": row.bounds,
            "title": row.title,
        ]
    }
    guard let img = cgImg else {
        let errStr = capErr ?? "无法抓取单窗实时画面"
        let code: String
        if errStr == "screen_recording_permission_required" {
            code = "screen_recording_permission_required"
        } else if errStr.hasPrefix("screen_capture_timeout") {
            code = "screen_capture_timeout"
        } else if errStr == "capture_blank_frame" || (imgStats?.isBlank ?? false) {
            code = "capture_blank_frame"
        } else {
            code = "capture_failed"
        }
        var failRes: [String: Any] = [
            "ok": false,
            "errorCode": code,
            "error": errStr,
            "sckTimedOut": errStr.hasPrefix("screen_capture_timeout"),
            "windowState": row.state,
            "overlayVisibility": overlayVisibilityForState(row.state),
            "windowBounds": row.bounds,
            "title": row.title,
            "permissions": permissionStatus(),
        ]
        if let st = imgStats { failRes["imageStats"] = st.asDict() }
        return failRes
    }
    if let st = imgStats, st.isBlank {
        return [
            "ok": false,
            "errorCode": "capture_blank_frame",
            "error": "抓到的单窗画面为空白/全黑帧，已跳过展示",
            "captureEngine": capEngine,
            "imageStats": st.asDict(),
            "windowState": row.state,
            "overlayVisibility": overlayVisibilityForState(row.state),
            "windowBounds": row.bounds,
            "title": row.title,
        ]
    }
    guard let (encoded, mime) = encodeImage(img, jpegQuality: 0.78) else {
        return ["ok": false, "errorCode": "encode_failed", "error": "画面编码失败"]
    }
    let winW = max(1.0, Double(row.bounds[2]))
    let winH = max(1.0, Double(row.bounds[3]))
    let imgW = max(1, img.width)
    let imgH = max(1, img.height)
    let imgScale = Double(imgW) / winW
    let ptsPerPx = winW / Double(imgW)
    let dataUrl = "data:\(mime);base64," + encoded.base64EncodedString()
    var res: [String: Any] = [
        "ok": true,
        "mime": mime,
        "format": (mime == "image/jpeg") ? "JPEG" : "PNG",
        "width": imgW,
        "height": imgH,
        "imageWidth": imgW,
        "imageHeight": imgH,
        "windowWidth": winW,
        "windowHeight": winH,
        "imageScale": imgScale,
        "pointsPerPixel": ptsPerPx,
        "displayBackingScale": row.displayBackingScale,
        "dataUrl": dataUrl,
        "captureEngine": capEngine,
        "title": row.title,
        "windowState": row.state,
        "minimized": row.isMinimized,
        "isMinimized": row.isMinimized,
        "isFullScreen": row.isFullScreen,
        "onOtherSpace": row.onOtherSpace,
        "overlayVisibility": overlayVisibilityForState(row.state),
        "windowBounds": row.bounds,
    ]
    if let st = imgStats { res["imageStats"] = st.asDict() }
    return res
}

func handleGetWindowRect(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = paramInt(params, "pid"), pidVal > 0,
          let winNum = paramInt(params, "windowNumber"), winNum > 0 else {
        return ["ok": false, "errorCode": "invalid_target", "error": "缺少目标窗口标识"]
    }
    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
        return ["ok": false, "errorCode": "window_closed", "error": "目标窗口已关闭"]
    }
    let b = row.bounds
    let w = b[2]
    let h = b[3]
    if w <= 0 || h <= 0 {
        return ["ok": false, "errorCode": "empty_window_size", "error": "目标窗口尺寸为空"]
    }
    let wb = windowBoundsDict(b)
    return [
        "ok": true,
        "targetId": "mac:\(pid):\(windowNumber)",
        "windowState": row.state,
        "minimized": row.isMinimized,
        "isMinimized": row.isMinimized,
        "isFullScreen": row.isFullScreen,
        "onOtherSpace": row.onOtherSpace,
        "displayBackingScale": row.displayBackingScale,
        "rect": b,
        "bounds": wb,
        "windowBounds": wb,
        "viewport": ["width": w, "height": h, "w": w, "h": h],
        "width": w,
        "height": h,
    ]
}

func handleObserveWindow(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = paramInt(params, "pid"), let winNum = paramInt(params, "windowNumber") else {
        return ["ok": false, "errorCode": "invalid_target", "error": "缺少目标窗口标识"]
    }
    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    let capture = ((params["capture"] as? String) ?? "none").lowercased()
    let ocrMode = ((params["ocr"] as? String) ?? "auto").lowercased()
    let maxNodes = paramInt(params, "max_nodes") ?? 160
    let textOffset = max(0, paramInt(params, "text_offset") ?? 0)
    let maxTextChars = max(200, min(paramInt(params, "max_text_chars") ?? 6000, 20000))
    let cropBounds = paramIntArray(params, "crop_bounds")
    let elementId = (params["element_id"] as? String) ?? ""
    let zoomScale = paramDouble(params, "zoom_scale")
    let maxLongEdge = resolveMaxLongEdge(params)
    let imageFormat = resolveImageFormat(params)

    guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
        streamManager.stopWindow(windowNumber)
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
        "minimized": row.isMinimized,
        "isMinimized": row.isMinimized,
        "isFullScreen": row.isFullScreen,
        "onOtherSpace": row.onOtherSpace,
        "displayBackingScale": row.displayBackingScale,
        "overlayVisibility": overlayVisibilityForState(row.state),
        "bounds": row.bounds,
        "windowBounds": windowBoundsDict(row.bounds),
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
        let (cgImg, capErr, capEngine, imgStats) = captureWindowCGImage(
            windowNumber: windowNumber,
            maxWidth: 0,
            timeoutSeconds: 4.0,
            windowBounds: row.bounds
        )
        if let fullImg = cgImg {
            result["captureEngine"] = capEngine
            if let st = imgStats { result["imageStats"] = st.asDict() }
            var targetImg = fullImg
            var originX = 0.0
            var originY = 0.0
            var refW = Double(row.bounds[2])
            var refH = Double(row.bounds[3])
            var usedCrop: [Int]? = nil

            if capture == "region" {
                var rect = (cropBounds?.count == 4) ? normalizeRegionBounds(cropBounds!, winBounds: row.bounds) : nil
                if rect == nil && !elementId.isEmpty {
                    if let hit = controls.first(where: { ($0["elementId"] as? String) == elementId }),
                       let b = hit["bounds"] as? [Int], b.count == 4 {
                        let pad = 24
                        rect = [max(0, b[0] - pad), max(0, b[1] - pad), b[2] + pad * 2, b[3] + pad * 2]
                    }
                }
                if var r = rect, let cropped = cropImage(fullImg, winBounds: row.bounds, crop: r) {
                    r[0] = max(0, r[0]); r[1] = max(0, r[1])
                    r[2] = min(row.bounds[2] - r[0], max(1, r[2])); r[3] = min(row.bounds[3] - r[1], max(1, r[3]))
                    targetImg = cropped
                    originX = Double(r[0])
                    originY = Double(r[1])
                    refW = Double(r[2])
                    refH = Double(r[3])
                    usedCrop = r
                }
            }

            if wantsOcr {
                let (ocrLines, ocrText, ocrErr, _) = runVisionOCR(targetImg, originX: originX, originY: originY, refW: refW, refH: refH)
                result["ocrLines"] = ocrLines
                result["ocrLineCount"] = ocrLines.count
                result["ocrText"] = ocrText
                result["ocrEngine"] = "apple_vision"
                if let oe = ocrErr { result["ocrError"] = oe }
            }

            if wantsCapture {
                let outImg = normalizeCaptureImage(targetImg, zoomScale: zoomScale, maxLongEdge: maxLongEdge)
                if let (imgData, mime, fmtUpper) = encodeNormalizedImage(outImg, format: imageFormat, jpegQuality: 0.82) {
                    let b64 = imgData.base64EncodedString()
                    let ext = (fmtUpper == "JPEG") ? "jpg" : "png"
                    let imgW = max(1, outImg.width)
                    let imgH = max(1, outImg.height)
                    let winW = max(1.0, Double(row.bounds[2]))
                    let winH = max(1.0, Double(row.bounds[3]))
                    let scaleRefW = (usedCrop != nil) ? max(1.0, refW) : winW
                    let imgScale = Double(imgW) / scaleRefW
                    let ptsPerPx = scaleRefW / Double(imgW)
                    var srcDict: [String: Any] = [
                        "kind": "desktop-capture",
                        "targetId": "mac:\(pid):\(windowNumber)",
                        "captureMode": capture,
                    ]
                    if let c = usedCrop { srcDict["crop"] = c }
                    result["image"] = [
                        "name": "mac_\(windowNumber)_\(snapVer).\(ext)",
                        "bytes": imgData.count,
                        "mime": mime,
                        "format": fmtUpper,
                        "width": imgW,
                        "height": imgH,
                        "imageWidth": imgW,
                        "imageHeight": imgH,
                        "windowWidth": winW,
                        "windowHeight": winH,
                        "imageScale": imgScale,
                        "pointsPerPixel": ptsPerPx,
                        "displayBackingScale": row.displayBackingScale,
                        "data_url": "data:\(mime);base64,\(b64)",
                        "source": srcDict,
                    ]
                    result["captureMode"] = capture
                    result["imageWidth"] = imgW
                    result["imageHeight"] = imgH
                    result["windowWidth"] = winW
                    result["windowHeight"] = winH
                    result["imageScale"] = imgScale
                    result["pointsPerPixel"] = ptsPerPx
                    result["displayBackingScale"] = row.displayBackingScale
                    result["mime"] = mime
                    result["format"] = fmtUpper
                }
            }
        } else if let err = capErr {
            result["captureError"] = err
            if err.hasPrefix("screen_capture_timeout") {
                result["sckTimedOut"] = true
            }
            if let st = imgStats {
                result["imageStats"] = st.asDict()
            }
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

// MARK: - M4.2 Parameter & Image Helpers

func paramInt(_ params: [String: Any], _ key: String) -> Int? {
    guard let raw = params[key] else { return nil }
    if CFGetTypeID(raw as AnyObject) == CFBooleanGetTypeID() { return nil }
    if let n = raw as? NSNumber { return n.intValue }
    if let i = raw as? Int { return i }
    if let s = raw as? String, let i = Int(s) { return i }
    return nil
}

func paramDouble(_ params: [String: Any], _ key: String) -> Double? {
    guard let raw = params[key] else { return nil }
    if CFGetTypeID(raw as AnyObject) == CFBooleanGetTypeID() { return nil }
    if let d = raw as? Double { return d.isFinite ? d : nil }
    if let n = raw as? NSNumber {
        let d = n.doubleValue
        return d.isFinite ? d : nil
    }
    if let i = raw as? Int { return Double(i) }
    if let s = raw as? String, let d = Double(s.trimmingCharacters(in: .whitespacesAndNewlines)), d.isFinite {
        return d
    }
    return nil
}

func paramBool(_ params: [String: Any], _ key: String, defaultVal: Bool = false) -> Bool {
    if let b = params[key] as? Bool { return b }
    if let n = params[key] as? NSNumber { return n.boolValue }
    return defaultVal
}

func paramIntArray(_ params: [String: Any], _ key: String) -> [Int]? {
    guard let arr = params[key] as? [Any] else { return nil }
    var out: [Int] = []
    for item in arr {
        if let n = item as? NSNumber {
            out.append(n.intValue)
        } else if let i = item as? Int {
            out.append(i)
        } else {
            return nil
        }
    }
    return out
}

func windowBoundsDict(_ b: [Int]) -> [String: Any] {
    return ["x": b[0], "y": b[1], "w": b[2], "h": b[3]]
}

func thumbnailGray64(_ img: CGImage) -> [UInt8]? {
    let w = 64
    let h = 64
    var buf = [UInt8](repeating: 0, count: w * h)
    let colorSpace = CGColorSpaceCreateDeviceGray()
    let ok = buf.withUnsafeMutableBytes { raw -> Bool in
        guard let ptr = raw.baseAddress,
              let ctx = CGContext(
                  data: ptr, width: w, height: h,
                  bitsPerComponent: 8, bytesPerRow: w,
                  space: colorSpace, bitmapInfo: CGImageAlphaInfo.none.rawValue
              ) else { return false }
        ctx.interpolationQuality = .low
        ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
        return true
    }
    return ok ? buf : nil
}

func thumbnailRGBA64(_ img: CGImage) -> [UInt8]? {
    let w = 64
    let h = 64
    var buf = [UInt8](repeating: 0, count: w * h * 4)
    let cs = CGColorSpace(name: CGColorSpace.sRGB) ?? CGColorSpaceCreateDeviceRGB()
    let ok = buf.withUnsafeMutableBytes { raw -> Bool in
        guard let ptr = raw.baseAddress,
              let ctx = CGContext(
                  data: ptr, width: w, height: h,
                  bitsPerComponent: 8, bytesPerRow: w * 4,
                  space: cs, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
              ) else { return false }
        ctx.interpolationQuality = .low
        ctx.clear(CGRect(x: 0, y: 0, width: w, height: h))
        ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
        return true
    }
    return ok ? buf : nil
}

struct VisualDiffMetrics {
    let different: Bool
    let changedPixels: Int
    let strongChangedPixels: Int
    let totalPixels: Int
    let bboxWidth: Int
    let bboxHeight: Int
    let isCaretStrip: Bool
}

func analyzeVisualDiff(_ a: CGImage?, _ b: CGImage?) -> VisualDiffMetrics {
    let w = 64
    let h = 64
    let totalPixels = w * h
    guard let imgA = a, let imgB = b else {
        return VisualDiffMetrics(different: true, changedPixels: totalPixels, strongChangedPixels: totalPixels, totalPixels: totalPixels, bboxWidth: w, bboxHeight: h, isCaretStrip: false)
    }

    let perPixelThreshold = 18
    let strongPixelThreshold = 36
    let minChangedPixels = max(16, Int(Double(totalPixels) * 0.004))

    var changedPixels = 0
    var strongChangedPixels = 0
    var minX = w
    var maxX = -1
    var minY = h
    var maxY = -1

    if let rgbaA = thumbnailRGBA64(imgA), let rgbaB = thumbnailRGBA64(imgB),
       rgbaA.count == totalPixels * 4, rgbaB.count == totalPixels * 4 {
        for y in 0..<h {
            for x in 0..<w {
                let base = (y * w + x) * 4
                let rA = Int(rgbaA[base])
                let gA = Int(rgbaA[base + 1])
                let bA = Int(rgbaA[base + 2])
                let rB = Int(rgbaB[base])
                let gB = Int(rgbaB[base + 1])
                let bB = Int(rgbaB[base + 2])
                let dR = abs(rA - rB)
                let dG = abs(gA - gB)
                let dB = abs(bA - bB)
                let lumaA = (rA * 77 + gA * 150 + bA * 29) >> 8
                let lumaB = (rB * 77 + gB * 150 + bB * 29) >> 8
                let dLuma = abs(lumaA - lumaB)
                let delta = max(dLuma, max(dR, max(dG, dB)))
                if delta >= perPixelThreshold {
                    changedPixels += 1
                    if delta >= strongPixelThreshold {
                        strongChangedPixels += 1
                    }
                    if x < minX { minX = x }
                    if x > maxX { maxX = x }
                    if y < minY { minY = y }
                    if y > maxY { maxY = y }
                }
            }
        }
    } else if let grayA = thumbnailGray64(imgA), let grayB = thumbnailGray64(imgB),
              grayA.count == totalPixels, grayB.count == totalPixels {
        for y in 0..<h {
            for x in 0..<w {
                let idx = y * w + x
                let delta = abs(Int(grayA[idx]) - Int(grayB[idx]))
                if delta >= perPixelThreshold {
                    changedPixels += 1
                    if delta >= strongPixelThreshold {
                        strongChangedPixels += 1
                    }
                    if x < minX { minX = x }
                    if x > maxX { maxX = x }
                    if y < minY { minY = y }
                    if y > maxY { maxY = y }
                }
            }
        }
    } else {
        return VisualDiffMetrics(different: true, changedPixels: totalPixels, strongChangedPixels: totalPixels, totalPixels: totalPixels, bboxWidth: w, bboxHeight: h, isCaretStrip: false)
    }

    guard changedPixels > 0, maxX >= minX, maxY >= minY else {
        return VisualDiffMetrics(different: false, changedPixels: 0, strongChangedPixels: 0, totalPixels: totalPixels, bboxWidth: 0, bboxHeight: 0, isCaretStrip: false)
    }

    let bboxW = maxX - minX + 1
    let bboxH = maxY - minY + 1
    // Filter tiny 2x14 (or 14x2) blinking text caret strips so blinking cursors never trigger false screenChanged=true.
    let isCaretStrip = (bboxW <= 2 && bboxH <= 14) || (bboxH <= 2 && bboxW <= 14)
    if isCaretStrip {
        return VisualDiffMetrics(different: false, changedPixels: changedPixels, strongChangedPixels: strongChangedPixels, totalPixels: totalPixels, bboxWidth: bboxW, bboxHeight: bboxH, isCaretStrip: true)
    }

    let meetsGlobalThreshold = (changedPixels >= minChangedPixels)
    let bboxArea = max(1, bboxW * bboxH)
    let density = Double(changedPixels) / Double(bboxArea)
    // Allow genuine concentrated localized UI changes (e.g. small checkbox/radio toggle) outside a 2x14 caret strip.
    let concentratedLocalized = (bboxW >= 3 && bboxH >= 3 && bboxW <= 12 && bboxH <= 12 && strongChangedPixels >= 8 && density >= 0.45)

    return VisualDiffMetrics(
        different: meetsGlobalThreshold || concentratedLocalized,
        changedPixels: changedPixels,
        strongChangedPixels: strongChangedPixels,
        totalPixels: totalPixels,
        bboxWidth: bboxW,
        bboxHeight: bboxH,
        isCaretStrip: false
    )
}

func imagesVisuallyDifferent(_ a: CGImage?, _ b: CGImage?) -> Bool {
    return analyzeVisualDiff(a, b).different
}

func imagesVisuallyDifferentDebounced(
    windowNumber: UInt32,
    baseline: CGImage,
    initialAfter: CGImage?,
    windowBounds: [Int]? = nil,
    settleMs: Int = 60
) -> Bool {
    guard let firstAfter = initialAfter else { return true }
    let firstDiff = analyzeVisualDiff(baseline, firstAfter)
    if !firstDiff.different {
        return false
    }
    let ms = max(20, min(200, settleMs))
    let settleStart = Date()
    usleep(useconds_t(ms * 1000))
    // Large unmistakable UI change (>= 96 changed pixels) settles in-place without an extra capture round-trip.
    if firstDiff.changedPixels >= 96 {
        return true
    }
    let (settledImg, _, _, _) = captureWindowCGImage(
        windowNumber: windowNumber,
        maxWidth: 0,
        timeoutSeconds: 1.5,
        minCapturedAt: settleStart,
        windowBounds: windowBounds
    )
    if let secondAfter = settledImg {
        return analyzeVisualDiff(baseline, secondAfter).different
    }
    return firstDiff.different
}

// MARK: - M4.2 Keycode Map & Event Delivery (Tier 2 CGEventPostToPid + Tier 3 Cooperative Foreground)

let macKeyCodeMap: [String: CGKeyCode] = [
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "equal": 24,
    "9": 25, "7": 26, "-": 27, "minus": 27, "8": 28, "0": 29,
    "]": 30, "rightbracket": 30, "o": 31, "u": 32, "[": 33, "leftbracket": 33,
    "i": 34, "p": 35, "return": 36, "enter": 36, "l": 37, "j": 38, "'": 39, "quote": 39,
    "k": 40, ";": 41, "semicolon": 41, "\\": 42, "backslash": 42, ",": 43, "comma": 43,
    "/": 44, "slash": 44, "n": 45, "m": 46, ".": 47, "period": 47,
    "tab": 48, "space": 49, "`": 50, "grave": 50,
    "backspace": 51, "delete_backward": 51, "escape": 53, "esc": 53,
    "f5": 96, "f6": 97, "f7": 98, "f3": 99, "f8": 100, "f9": 101,
    "f11": 103, "f10": 109, "f12": 111, "home": 115, "pageup": 116, "page_up": 116,
    "delete": 117, "forwarddelete": 117, "f4": 118, "end": 119, "f2": 120,
    "pagedown": 121, "page_down": 121, "f1": 122,
    "left": 123, "arrowleft": 123, "right": 124, "arrowright": 124,
    "down": 125, "arrowdown": 125, "up": 126, "arrowup": 126,
]

let macCtrlToCmdKeys: Set<String> = [
    "a", "c", "v", "x", "z", "y", "s", "f", "w", "t", "l", "r", "n", "p",
]

func isSecureInputActive() -> Bool {
    return IsSecureEventInputEnabled()
}

func secureInputErrorResponse(completedStepIndex: Int? = nil, totalSteps: Int? = nil) -> [String: Any] {
    var res: [String: Any] = [
        "ok": false,
        "errorCode": "secure_input_active",
        "secureInputActive": true,
        "inputOccupied": false,
        "focusStolenByApp": false,
        "error": "检测到 macOS 安全输入模式（Secure Event Input）已开启（可能处于密码框、终端安全输入或锁屏凭据界面），模拟按键会被系统拦截；已中止键入，请切离密码框或通过 desktop_request_input 请用户手动输入。",
    ]
    if let idx = completedStepIndex { res["completedStepIndex"] = idx }
    if let tot = totalSteps { res["totalSteps"] = tot }
    return res
}

func parseKeyCombo(_ raw: String, rawCtrl: Bool = false) -> (CGKeyCode, CGEventFlags)? {
    let tokens = raw.split(separator: "+").map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }.filter { !$0.isEmpty }
    guard !tokens.isEmpty else { return nil }
    var flags: CGEventFlags = []
    var hasCtrl = false
    var hasCmd = false
    var mainKey: CGKeyCode? = nil
    var mainToken = ""
    for tok in tokens {
        switch tok {
        case "cmd", "command", "meta", "super", "win":
            flags.insert(.maskCommand)
            hasCmd = true
        case "ctrl", "control":
            hasCtrl = true
        case "alt", "option", "opt":
            flags.insert(.maskAlternate)
        case "shift":
            flags.insert(.maskShift)
        default:
            if let code = macKeyCodeMap[tok] {
                mainKey = code
                mainToken = tok
            } else {
                return nil
            }
        }
    }
    guard let code = mainKey else { return nil }
    if hasCtrl {
        if !rawCtrl && !hasCmd && macCtrlToCmdKeys.contains(mainToken) {
            flags.insert(.maskCommand)
        } else {
            flags.insert(.maskControl)
        }
    }
    return (code, flags)
}

func deliverCGEvent(_ event: CGEvent, pid: pid_t, foreground: Bool) {
    if foreground {
        event.post(tap: .cghidEventTap)
    } else {
        // Tier 2 pure-background delivery targeted directly at target PID (does not move cursor or steal focus).
        event.postToPid(pid)
    }
}

struct MacIdleWaitResult {
    let idle: Bool
    let waitedMs: Int
    let interrupted: Bool
    let abortReason: String?
    let busyReason: String?
}

struct MacBrakeInterrupt {
    let yieldReason: String?
    let abortReason: String?
    let errorCode: String

    var isMouseReclaim: Bool {
        return errorCode == "user_reclaimed_mouse" || yieldReason == "user_reclaimed_mouse"
    }

    func asErrorDict(
        completedStepIndex: Int? = nil,
        totalSteps: Int? = nil,
        broughtForeground: Bool = false,
        cursorRestored: Bool = false,
        focusRestored: Bool = false,
        waitedIdleMs: Int? = nil
    ) -> [String: Any] {
        var dict: [String: Any] = [
            "ok": false,
            "interrupted": true,
            "reclaimedByUser": true,
            "errorCode": errorCode,
            "deliveryMode": "cooperative_foreground",
            "inputOccupied": true,
            "focusStolenByApp": broughtForeground,
            "cursorRestored": cursorRestored,
            "focusRestored": focusRestored,
        ]
        if let yr = yieldReason { dict["yieldReason"] = yr }
        if let ar = abortReason { dict["abortReason"] = ar }
        if let idx = completedStepIndex { dict["completedStepIndex"] = idx }
        if let tot = totalSteps { dict["totalSteps"] = tot }
        if let w = waitedIdleMs, w > 0 { dict["waitedIdleMs"] = w }
        if errorCode == "user_pressed_esc" {
            dict["error"] = "检测到用户按下 Esc，已立即中止前台输入并恢复现场。"
        } else {
            dict["error"] = "检测到用户移动或操作鼠标，已立即让出前台输入并归还控制权。"
        }
        return dict
    }
}

final class MacCooperativeBrake {
    static let mouseEventTypes: [CGEventType] = [
        .mouseMoved, .leftMouseDown, .rightMouseDown, .leftMouseDragged, .rightMouseDragged, .scrollWheel,
    ]
    static let keyEventTypes: [CGEventType] = [
        .keyDown, .flagsChanged,
    ]
    static let escKeyCode: CGKeyCode = 53

    private let lock = NSLock()
    private let monitorQueue = DispatchQueue(label: "org.modot.macdesktop.coopbrake", qos: .userInteractive)
    private var timer: DispatchSourceTimer? = nil
    private var running: Bool = false
    private var startedAt: Date = Date()

    private var interrupt: MacBrakeInterrupt? = nil
    private var expectedCursor: CGPoint? = nil
    private var lastKnownCursor: CGPoint? = nil
    private var inFlightSyntheticMouse: Int = 0
    private var lastSyntheticMouseAt: Date = Date.distantPast
    private var inFlightSyntheticKey: Int = 0
    private var lastSyntheticKeyAt: Date = Date.distantPast
    private var syntheticEscActive: Bool = false
    private var lastSyntheticEscAt: Date = Date.distantPast

    private let cursorThresholdPx: Double = 6.0
    private let syntheticGraceSec: TimeInterval = 0.085

    deinit {
        stop()
    }

    static func minSecondsSinceLastEvent(_ types: [CGEventType]) -> Double {
        var minSec = Double.greatestFiniteMagnitude
        for evType in types {
            let s = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: evType)
            if s.isFinite && s >= 0.0 && s < minSec {
                minSec = s
            }
        }
        return minSec
    }

    static func waitForUserIdle(mouseIdleMs: Int = 450, keyIdleMs: Int = 950, maxWaitMs: Int = 6000) -> MacIdleWaitResult {
        let mIdleSec = Double(max(0, mouseIdleMs)) / 1000.0
        let kIdleSec = Double(max(0, keyIdleMs)) / 1000.0
        let limitMs = max(0, min(30_000, maxWaitMs))
        let t0 = Date()

        while true {
            let elapsedMs = Int(Date().timeIntervalSince(t0) * 1000.0)
            if CGEventSource.keyState(.combinedSessionState, key: 53) {
                return MacIdleWaitResult(
                    idle: false,
                    waitedMs: elapsedMs,
                    interrupted: true,
                    abortReason: "user_pressed_esc",
                    busyReason: "user_pressed_esc"
                )
            }
            let mouseBtnDown = CGEventSource.buttonState(.combinedSessionState, button: .left)
                || CGEventSource.buttonState(.combinedSessionState, button: .right)
            let mouseSec = minSecondsSinceLastEvent(mouseEventTypes)
            let keySec = minSecondsSinceLastEvent(keyEventTypes)
            let mouseIdle = !mouseBtnDown && (mouseSec >= mIdleSec)
            let keyIdle = (keySec >= kIdleSec)
            if mouseIdle && keyIdle {
                return MacIdleWaitResult(
                    idle: true,
                    waitedMs: elapsedMs,
                    interrupted: false,
                    abortReason: nil,
                    busyReason: nil
                )
            }
            if elapsedMs >= limitMs {
                let reason = !mouseIdle ? "user_active_mouse" : "user_active_keyboard"
                return MacIdleWaitResult(
                    idle: false,
                    waitedMs: elapsedMs,
                    interrupted: false,
                    abortReason: nil,
                    busyReason: reason
                )
            }
            usleep(25_000)
        }
    }

    func start() {
        let initialLoc = CGEvent(source: nil)?.location
        lock.lock()
        if running {
            lock.unlock()
            return
        }
        running = true
        startedAt = Date()
        interrupt = nil
        lastKnownCursor = initialLoc
        expectedCursor = initialLoc
        inFlightSyntheticMouse = 0
        lastSyntheticMouseAt = Date.distantPast
        inFlightSyntheticKey = 0
        lastSyntheticKeyAt = Date.distantPast
        syntheticEscActive = false
        lastSyntheticEscAt = Date.distantPast

        let t = DispatchSource.makeTimerSource(queue: monitorQueue)
        t.schedule(deadline: .now() + .milliseconds(20), repeating: .milliseconds(20), leeway: .milliseconds(5))
        t.setEventHandler { [weak self] in
            self?.pollOnce()
        }
        timer = t
        lock.unlock()
        t.resume()
    }

    func stop() {
        lock.lock()
        running = false
        let t = timer
        timer = nil
        lock.unlock()
        t?.cancel()
    }

    var isInterrupted: Bool {
        lock.lock()
        defer { lock.unlock() }
        return interrupt != nil
    }

    func currentInterrupt() -> MacBrakeInterrupt? {
        lock.lock()
        defer { lock.unlock() }
        return interrupt
    }

    func checkNow() -> MacBrakeInterrupt? {
        if let existing = currentInterrupt() {
            return existing
        }
        pollOnce()
        return currentInterrupt()
    }

    func beginSyntheticMouse(expectedLocation: CGPoint?) {
        lock.lock()
        inFlightSyntheticMouse += 1
        lastSyntheticMouseAt = Date()
        if let pt = expectedLocation {
            expectedCursor = pt
            lastKnownCursor = pt
        }
        lock.unlock()
    }

    func endSyntheticMouse(expectedLocation: CGPoint?) {
        let liveLoc = expectedLocation ?? CGEvent(source: nil)?.location
        lock.lock()
        inFlightSyntheticMouse = max(0, inFlightSyntheticMouse - 1)
        lastSyntheticMouseAt = Date()
        if let pt = liveLoc {
            expectedCursor = pt
            lastKnownCursor = pt
        }
        lock.unlock()
    }

    func beginSyntheticKey(keyCode: CGKeyCode) {
        let now = Date()
        lock.lock()
        inFlightSyntheticKey += 1
        lastSyntheticKeyAt = now
        if keyCode == MacCooperativeBrake.escKeyCode {
            syntheticEscActive = true
            lastSyntheticEscAt = now
        }
        lock.unlock()
    }

    func endSyntheticKey(keyCode: CGKeyCode) {
        let now = Date()
        lock.lock()
        inFlightSyntheticKey = max(0, inFlightSyntheticKey - 1)
        lastSyntheticKeyAt = now
        if keyCode == MacCooperativeBrake.escKeyCode {
            syntheticEscActive = false
            lastSyntheticEscAt = now
        }
        lock.unlock()
    }

    private func triggerInterrupt(yieldReason: String?, abortReason: String?, errorCode: String) {
        lock.lock()
        if interrupt == nil {
            interrupt = MacBrakeInterrupt(yieldReason: yieldReason, abortReason: abortReason, errorCode: errorCode)
        }
        lock.unlock()
    }

    private func pollOnce() {
        let now = Date()
        lock.lock()
        if !running || interrupt != nil {
            lock.unlock()
            return
        }
        let mouseInFlight = (inFlightSyntheticMouse > 0)
        let hasSyntheticMouse = (lastSyntheticMouseAt != Date.distantPast)
        let mouseAge = hasSyntheticMouse ? now.timeIntervalSince(lastSyntheticMouseAt) : now.timeIntervalSince(startedAt)
        let escSuppressed = syntheticEscActive || (lastSyntheticEscAt != Date.distantPast && now.timeIntervalSince(lastSyntheticEscAt) < 0.12)
        let refCursor = expectedCursor ?? lastKnownCursor
        let sinceStart = now.timeIntervalSince(startedAt)
        lock.unlock()

        // 1. Live Esc key state check (highest priority -> immediate abort).
        if !escSuppressed && CGEventSource.keyState(.combinedSessionState, key: 53) {
            triggerInterrupt(yieldReason: nil, abortReason: "user_pressed_esc", errorCode: "user_pressed_esc")
            return
        }

        // 2. Cursor movement delta & CoreGraphics mouse event timestamp check (filtering our own synthetic timestamps).
        let curLoc = CGEvent(source: nil)?.location
        let mouseSec = MacCooperativeBrake.minSecondsSinceLastEvent(MacCooperativeBrake.mouseEventTypes)
        let outsideMouseWindow = !mouseInFlight && (!hasSyntheticMouse || mouseAge >= syntheticGraceSec)

        if outsideMouseWindow {
            if let cur = curLoc, let ref = refCursor {
                let dist = hypot(Double(cur.x - ref.x), Double(cur.y - ref.y))
                if dist >= cursorThresholdPx {
                    triggerInterrupt(yieldReason: "user_reclaimed_mouse", abortReason: nil, errorCode: "user_reclaimed_mouse")
                    return
                }
            }
            let refSince = hasSyntheticMouse ? mouseAge : sinceStart
            let margin = hasSyntheticMouse ? 0.015 : 0.005
            if mouseSec < 0.060 && (mouseSec + margin) < refSince {
                triggerInterrupt(yieldReason: "user_reclaimed_mouse", abortReason: nil, errorCode: "user_reclaimed_mouse")
                return
            }
        } else if let cur = curLoc, let ref = refCursor {
            let dist = hypot(Double(cur.x - ref.x), Double(cur.y - ref.y))
            if dist >= 48.0 && mouseAge > 0.025 {
                triggerInterrupt(yieldReason: "user_reclaimed_mouse", abortReason: nil, errorCode: "user_reclaimed_mouse")
                return
            }
        }
    }
}

func idleWaitErrorResponse(
    _ idleRes: MacIdleWaitResult,
    completedStepIndex: Int = 0,
    totalSteps: Int? = nil
) -> [String: Any] {
    var dict: [String: Any] = [
        "ok": false,
        "interrupted": true,
        "reclaimedByUser": true,
        "deliveryMode": "cooperative_foreground",
        "inputOccupied": false,
        "focusStolenByApp": false,
        "waitedIdleMs": idleRes.waitedMs,
        "completedStepIndex": completedStepIndex,
    ]
    if let tot = totalSteps { dict["totalSteps"] = tot }
    if idleRes.interrupted, let ar = idleRes.abortReason {
        dict["abortReason"] = ar
        dict["errorCode"] = ar
        dict["error"] = "等待空闲期间检测到用户按下 Esc，已立即中止前台操作。"
    } else {
        dict["yieldReason"] = "user_busy_timeout"
        dict["errorCode"] = "user_busy_timeout"
        if let br = idleRes.busyReason { dict["busyReason"] = br }
        dict["error"] = "检测到用户正在活跃操作键鼠，等待空闲超时（\(idleRes.waitedMs)ms），已放弃抢占前台焦点。"
    }
    return dict
}

func sendKeyPress(pid: pid_t, keyCode: CGKeyCode, flags: CGEventFlags, foreground: Bool, brake: MacCooperativeBrake? = nil) {
    if foreground, let b = brake, b.checkNow() != nil { return }
    let src = CGEventSource(stateID: .privateState)
    guard let down = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true),
          let up = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false) else {
        return
    }
    down.flags = flags
    up.flags = flags
    if foreground { brake?.beginSyntheticKey(keyCode: keyCode) }
    deliverCGEvent(down, pid: pid, foreground: foreground)
    usleep(14_000)
    deliverCGEvent(up, pid: pid, foreground: foreground)
    if foreground { brake?.endSyntheticKey(keyCode: keyCode) }
    usleep(8_000)
}

func sendUnicodeText(pid: pid_t, text: String, foreground: Bool, brake: MacCooperativeBrake? = nil) {
    let src = CGEventSource(stateID: .privateState)
    let normalized = text.replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n")
    let lines = normalized.components(separatedBy: "\n")
    for (lineIdx, segment) in lines.enumerated() {
        if foreground, let b = brake, b.checkNow() != nil { return }
        if !segment.isEmpty {
            let units: [UniChar] = Array(segment.utf16)
            var idx = 0
            while idx < units.count {
                if foreground, let b = brake, b.checkNow() != nil { return }
                var end = min(idx + 16, units.count)
                // Guard UTF-16 high surrogate (0xD800...0xDBFF) at chunk boundary so emoji & rare CJK pairs are never split.
                if end < units.count && end > idx + 1 {
                    let lastUnit = units[end - 1]
                    if lastUnit >= 0xD800 && lastUnit <= 0xDBFF {
                        end -= 1
                    }
                }
                let slice = Array(units[idx..<end])
                slice.withUnsafeBufferPointer { buf in
                    guard let base = buf.baseAddress else { return }
                    // Use unassigned virtualKey 0xFF instead of 0 (kVK_ANSI_A) to avoid CJK IME composing 'a'.
                    if let down = CGEvent(keyboardEventSource: src, virtualKey: CGKeyCode(0xFF), keyDown: true),
                       let up = CGEvent(keyboardEventSource: src, virtualKey: CGKeyCode(0xFF), keyDown: false) {
                        down.flags = []
                        up.flags = []
                        down.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: base)
                        up.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: base)
                        if foreground { brake?.beginSyntheticKey(keyCode: CGKeyCode(0xFF)) }
                        deliverCGEvent(down, pid: pid, foreground: foreground)
                        usleep(10_000)
                        deliverCGEvent(up, pid: pid, foreground: foreground)
                        if foreground { brake?.endSyntheticKey(keyCode: CGKeyCode(0xFF)) }
                        usleep(6_000)
                    }
                }
                idx = end
            }
        }
        // Anti-mis-send: NEVER convert '\n' to bare Return (keyCode 36 without Shift); use Shift+Return so chat drafts never send!
        if lineIdx + 1 < lines.count {
            if foreground, let b = brake, b.checkNow() != nil { return }
            sendKeyPress(pid: pid, keyCode: 36, flags: [.maskShift], foreground: foreground, brake: brake)
        }
    }
}

let clipboardLock = NSLock()
let maxClipboardBackupBytes = 32 * 1024 * 1024
let pasteboardTransientType = NSPasteboard.PasteboardType("org.nspasteboard.TransientType")
let pasteboardConcealedType = NSPasteboard.PasteboardType("org.nspasteboard.ConcealedType")
let pasteboardAutoGeneratedType = NSPasteboard.PasteboardType("org.nspasteboard.AutoGeneratedType")

struct SavedPasteboardItem {
    let entries: [(NSPasteboard.PasteboardType, Data)]
}

struct PasteboardBackup {
    let items: [SavedPasteboardItem]
    let truncated: Bool
}

struct PasteClipboardResult {
    let ok: Bool
    let restored: Bool
    let restoreSkipped: String?
    let error: String?
}

func backupPasteboard(_ pb: NSPasteboard) -> PasteboardBackup {
    let rawItems = pb.pasteboardItems ?? [NSPasteboardItem]()
    var saved: [SavedPasteboardItem] = []
    var totalBytes = 0
    var truncated = false
    for item in rawItems {
        var entries: [(NSPasteboard.PasteboardType, Data)] = []
        for ptype in item.types {
            guard let data = item.data(forType: ptype) else { truncated = true; continue }
            if totalBytes + data.count > maxClipboardBackupBytes {
                truncated = true
                continue
            }
            totalBytes += data.count
            entries.append((ptype, data))
        }
        if !entries.isEmpty {
            saved.append(SavedPasteboardItem(entries: entries))
        }
    }
    return PasteboardBackup(items: saved, truncated: truncated)
}

func restorePasteboard(_ pb: NSPasteboard, backup: PasteboardBackup) {
    _ = pb.clearContents()
    guard !backup.items.isEmpty else { return }
    var restoredItems: [NSPasteboardItem] = []
    for saved in backup.items {
        let obj = NSPasteboardItem()
        for (ptype, data) in saved.entries {
            _ = obj.setData(data, forType: ptype)
        }
        restoredItems.append(obj)
    }
    if !restoredItems.isEmpty {
        _ = pb.writeObjects(restoredItems)
    }
}

func shouldUseClipboardPaste(_ text: String, inputMethod: String) -> Bool {
    let method = inputMethod.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if method == "paste" { return true }
    if method == "keys" { return false }
    if text.contains("\n") || text.contains("\r") { return true }
    if text.count >= 40 { return true }
    for scalar in text.unicodeScalars {
        if !scalar.isASCII { return true }
    }
    return false
}

func pasteTextViaClipboard(pid: pid_t, text: String, foreground: Bool, brake: MacCooperativeBrake? = nil) -> PasteClipboardResult {
    if foreground, let b = brake, b.checkNow() != nil {
        return PasteClipboardResult(ok: false, restored: true, restoreSkipped: nil, error: "interrupted_before_paste")
    }
    clipboardLock.lock()
    defer { clipboardLock.unlock() }

    let pb = NSPasteboard.general
    let beforeCount = pb.changeCount
    let backup = backupPasteboard(pb)
    let normalizedText = normalizeLineEndings(text)
    let item = NSPasteboardItem()
    _ = item.setString(normalizedText, forType: .string)
    _ = item.setData(Data(), forType: pasteboardTransientType)
    _ = item.setData(Data(), forType: pasteboardConcealedType)
    _ = item.setData(Data(), forType: pasteboardAutoGeneratedType)

    guard pb.changeCount == beforeCount, !backup.truncated else {
        let reason = backup.truncated ? "clipboard_backup_incomplete" : "clipboard_changed_externally"
        return PasteClipboardResult(ok: false, restored: false, restoreSkipped: reason, error: reason)
    }
    let clearedCount = pb.clearContents()
    let wroteOk = pb.writeObjects([item])
    let writtenCount = pb.changeCount
    guard wroteOk && writtenCount != beforeCount else {
        let unchanged = pb.changeCount == clearedCount
        if unchanged { restorePasteboard(pb, backup: backup) }
        return PasteClipboardResult(ok: false, restored: unchanged, restoreSkipped: unchanged ? nil : "clipboard_changed_externally", error: "clipboard_write_failed")
    }

    func stillOwnsPaste() -> Bool {
        return pb.changeCount == writtenCount && pb.string(forType: .string) == normalizedText
    }
    if foreground, let b = brake, b.checkNow() != nil {
        let unchanged = stillOwnsPaste()
        if unchanged { restorePasteboard(pb, backup: backup) }
        return PasteClipboardResult(ok: false, restored: unchanged, restoreSkipped: unchanged ? nil : "clipboard_changed_externally", error: "interrupted_before_paste")
    }
    guard stillOwnsPaste() else {
        return PasteClipboardResult(ok: false, restored: false, restoreSkipped: "clipboard_changed_externally", error: "clipboard_changed_externally")
    }
    sendKeyPress(pid: pid, keyCode: 9, flags: [.maskCommand], foreground: foreground, brake: brake)
    let settleMs = (text.count >= 500) ? 180 : 150
    if foreground, let b = brake {
        var remaining = settleMs
        while remaining > 0 {
            if b.checkNow() != nil { break }
            let chunk = min(20, remaining)
            usleep(useconds_t(chunk * 1000))
            remaining -= chunk
        }
    } else {
        usleep(useconds_t(settleMs * 1000))
    }

    // Only restore original pasteboard contents if changeCount still matches our write so user copies aren't clobbered.
    if stillOwnsPaste() {
        restorePasteboard(pb, backup: backup)
        return PasteClipboardResult(ok: true, restored: true, restoreSkipped: nil, error: nil)
    }
    return PasteClipboardResult(ok: true, restored: false, restoreSkipped: "clipboard_changed_externally", error: nil)
}

func copyFocusedAXElement(pid: pid_t) -> AXUIElement? {
    let appEl = AXUIElementCreateApplication(pid)
    _ = AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)
    if let focused = axCopyAttr(appEl, kAXFocusedUIElementAttribute as String),
       CFGetTypeID(focused) == AXUIElementGetTypeID() {
        return (focused as! AXUIElement)
    }
    let sysEl = AXUIElementCreateSystemWide()
    if let focused = axCopyAttr(sysEl, kAXFocusedUIElementAttribute as String),
       CFGetTypeID(focused) == AXUIElementGetTypeID() {
        let el = (focused as! AXUIElement)
        var elPid: pid_t = 0
        if AXUIElementGetPid(el, &elPid) == .success && elPid == pid {
            return el
        }
    }
    return nil
}

func isEditableAXElement(_ el: AXUIElement) -> Bool {
    let role = axString(el, kAXRoleAttribute as String)
    let subrole = axString(el, kAXSubroleAttribute as String)
    if role == "AXTextField" || role == "AXTextArea" || role == "AXComboBox" || role == "AXSecureTextField" || subrole == "AXSearchField" {
        return true
    }
    return axIsSettable(el, kAXValueAttribute as String)
}

func didClickFocusEditableControl(before: AXUIElement?, after: AXUIElement?, absPtr: [Int], absBounds: [Int]) -> Bool {
    guard let cur = after else { return false }
    let editable = isEditableAXElement(cur)
    let pt = CGPoint(x: Double(absPtr[0]), y: Double(absPtr[1]))
    if let prev = before {
        if !CFEqual(prev, cur) {
            if editable { return true }
            if let f = axFrame(cur), frameContainsPoint(f, pt, margin: 16.0) { return true }
            return false
        }
        // Focused element unchanged: accept only if click landed inside the already-focused editable control.
        if editable, let f = axFrame(cur) {
            return frameContainsPoint(f, pt, margin: 12.0) || rectIntersectionArea(f, absBounds) > 0
        }
        return false
    }
    return editable
}

func readAXElementText(_ el: AXUIElement) -> (String?, String?) {
    if let valObj = axCopyAttr(el, kAXValueAttribute as String) {
        if let s = valObj as? String {
            return (s, "ax_value")
        }
        if let n = valObj as? NSNumber {
            return (n.stringValue, "ax_value")
        }
    }
    if let selObj = axCopyAttr(el, kAXSelectedTextAttribute as String), let s = selObj as? String {
        return (s, "ax_selected_text")
    }
    let role = axString(el, kAXRoleAttribute as String)
    if role == "AXTextArea" || role == "AXGroup" || role == "AXWebArea" {
        var parts: [String] = []
        for child in axChildren(el) {
            let cRole = axString(child, kAXRoleAttribute as String)
            if cRole == "AXStaticText" || cRole == "AXTextArea" || cRole == "AXTextField" {
                let txt = axString(child, kAXValueAttribute as String)
                if !txt.isEmpty { parts.append(txt) }
            }
        }
        if !parts.isEmpty {
            return (parts.joined(separator: "\n"), "ax_value")
        }
    }
    return (nil, nil)
}

func readInputTextNonDestructive(
    pid: pid_t,
    windowNumber: UInt32,
    elementId: String,
    snapshotVersion: String
) -> (text: String?, method: String?, errorCode: String?, error: String?) {
    var targetEl: AXUIElement? = nil
    var cachedRole = ""
    let trimmedElId = elementId.trimmingCharacters(in: .whitespacesAndNewlines)
    let trimmedSnap = snapshotVersion.trimmingCharacters(in: .whitespacesAndNewlines)

    if !trimmedElId.isEmpty {
        // Strict snapshot validation — NEVER fall back to latest snapshot!
        if trimmedSnap.isEmpty {
            return (nil, nil, "stale_snapshot", "verify_input_text 缺少 snapshot_version，拒绝按旧 element_id 回落到最新快照；请先重新调用 desktop_observe。")
        }
        guard let snap = snapshots.get(trimmedSnap) else {
            return (nil, nil, "stale_snapshot", "快照版本 \(trimmedSnap) 已失效或已从缓存淘汰，请先重新调用 desktop_observe。")
        }
        guard snap.pid == pid && snap.windowNumber == windowNumber else {
            return (nil, nil, "stale_snapshot", "快照版本 \(trimmedSnap) 与当前目标窗口不匹配，请先重新调用 desktop_observe。")
        }
        guard let el = snap.elements[trimmedElId] else {
            return (nil, nil, "stale_snapshot", "控件 \(trimmedElId) 不属于快照 \(trimmedSnap)，请先重新调用 desktop_observe。")
        }
        targetEl = el
        cachedRole = snap.roles[trimmedElId] ?? ""
    } else {
        targetEl = copyFocusedAXElement(pid: pid)
    }

    guard let el = targetEl else {
        return (nil, nil, nil, nil)
    }
    let role = axString(el, kAXRoleAttribute as String)
    let subrole = axString(el, kAXSubroleAttribute as String)
    if role == "AXSecureTextField" || subrole == "AXSecureTextField" || cachedRole == "AXSecureTextField" {
        return (nil, nil, "secure_input_protected", "目标控件为 macOS 受保护密码框（AXSecureTextField），禁止读回内容。")
    }
    let (txt, method) = readAXElementText(el)
    return (txt, method, nil, nil)
}

func normalizeLineEndings(_ s: String) -> String {
    return s.replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n")
}

func tagBackgroundMouseWindow(_ event: CGEvent, windowNumber: UInt32, foreground: Bool) {
    guard !foreground && windowNumber > 0 else { return }
    // Attach WindowServer target window ID fields (kCGMouseEventWindowUnderMousePointer / ThatCanHandleThisEvent)
    // so CGEvent.postToPid delivers window-attributed mouse events even when the window is occluded.
    if let f1 = CGEventField(rawValue: 91) {
        event.setIntegerValueField(f1, value: Int64(windowNumber))
    }
    if let f2 = CGEventField(rawValue: 92) {
        event.setIntegerValueField(f2, value: Int64(windowNumber))
    }
}

func sendMouseMove(pid: pid_t, pt: CGPoint, foreground: Bool, windowNumber: UInt32 = 0, brake: MacCooperativeBrake? = nil) {
    if foreground, let b = brake, b.checkNow() != nil { return }
    let src = CGEventSource(stateID: .privateState)
    if let ev = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
        tagBackgroundMouseWindow(ev, windowNumber: windowNumber, foreground: foreground)
        if foreground { brake?.beginSyntheticMouse(expectedLocation: pt) }
        deliverCGEvent(ev, pid: pid, foreground: foreground)
        if foreground { brake?.endSyntheticMouse(expectedLocation: pt) }
    }
}

func sendMouseClick(pid: pid_t, pt: CGPoint, right: Bool, clicks: Int, foreground: Bool, windowNumber: UInt32 = 0, brake: MacCooperativeBrake? = nil) {
    if foreground, let b = brake, b.checkNow() != nil { return }
    let src = CGEventSource(stateID: .privateState)
    let downType: CGEventType = right ? .rightMouseDown : .leftMouseDown
    let upType: CGEventType = right ? .rightMouseUp : .leftMouseUp
    let button: CGMouseButton = right ? .right : .left
    sendMouseMove(pid: pid, pt: pt, foreground: foreground, windowNumber: windowNumber, brake: brake)
    if foreground, let b = brake, b.checkNow() != nil { return }
    usleep(12_000)
    for clickIdx in 1...max(1, clicks) {
        if foreground, let b = brake, b.checkNow() != nil { return }
        if let down = CGEvent(mouseEventSource: src, mouseType: downType, mouseCursorPosition: pt, mouseButton: button),
           let up = CGEvent(mouseEventSource: src, mouseType: upType, mouseCursorPosition: pt, mouseButton: button) {
            down.setIntegerValueField(.mouseEventClickState, value: Int64(clickIdx))
            up.setIntegerValueField(.mouseEventClickState, value: Int64(clickIdx))
            tagBackgroundMouseWindow(down, windowNumber: windowNumber, foreground: foreground)
            tagBackgroundMouseWindow(up, windowNumber: windowNumber, foreground: foreground)
            if foreground { brake?.beginSyntheticMouse(expectedLocation: pt) }
            deliverCGEvent(down, pid: pid, foreground: foreground)
            usleep(18_000)
            deliverCGEvent(up, pid: pid, foreground: foreground)
            if foreground { brake?.endSyntheticMouse(expectedLocation: pt) }
            if clickIdx < clicks {
                if foreground, let b = brake, b.checkNow() != nil { return }
                usleep(35_000)
            }
        }
    }
}

func sendMouseDrag(pid: pid_t, from: CGPoint, to: CGPoint, segments: Int, foreground: Bool, windowNumber: UInt32 = 0, brake: MacCooperativeBrake? = nil) {
    if foreground, let b = brake, b.checkNow() != nil { return }
    let src = CGEventSource(stateID: .privateState)
    let segs = max(4, min(24, segments))
    sendMouseMove(pid: pid, pt: from, foreground: foreground, windowNumber: windowNumber, brake: brake)
    if foreground, let b = brake, b.checkNow() != nil { return }
    usleep(12_000)
    if foreground, let b = brake, b.checkNow() != nil { return }
    var lastPt = from
    var mouseDownSent = false
    if let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: from, mouseButton: .left) {
        tagBackgroundMouseWindow(down, windowNumber: windowNumber, foreground: foreground)
        if foreground { brake?.beginSyntheticMouse(expectedLocation: from) }
        deliverCGEvent(down, pid: pid, foreground: foreground)
        if foreground { brake?.endSyntheticMouse(expectedLocation: from) }
        mouseDownSent = true
    }
    usleep(16_000)
    for i in 1...segs {
        if foreground, let b = brake, b.checkNow() != nil { break }
        let t = CGFloat(i) / CGFloat(segs)
        let pt = CGPoint(x: from.x + (to.x - from.x) * t, y: from.y + (to.y - from.y) * t)
        lastPt = pt
        if let drag = CGEvent(mouseEventSource: src, mouseType: .leftMouseDragged, mouseCursorPosition: pt, mouseButton: .left) {
            tagBackgroundMouseWindow(drag, windowNumber: windowNumber, foreground: foreground)
            if foreground { brake?.beginSyntheticMouse(expectedLocation: pt) }
            deliverCGEvent(drag, pid: pid, foreground: foreground)
            if foreground { brake?.endSyntheticMouse(expectedLocation: pt) }
        }
        usleep(14_000)
    }
    if mouseDownSent {
        let upPt = (foreground && (brake?.isInterrupted ?? false)) ? (CGEvent(source: nil)?.location ?? lastPt) : lastPt
        if let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: upPt, mouseButton: .left) {
            tagBackgroundMouseWindow(up, windowNumber: windowNumber, foreground: foreground)
            if foreground { brake?.beginSyntheticMouse(expectedLocation: upPt) }
            deliverCGEvent(up, pid: pid, foreground: foreground)
            if foreground { brake?.endSyntheticMouse(expectedLocation: upPt) }
        }
    }
}

func sendScrollWheel(pid: pid_t, pt: CGPoint, delta: Int, foreground: Bool, windowNumber: UInt32 = 0, brake: MacCooperativeBrake? = nil) {
    if foreground, let b = brake, b.checkNow() != nil { return }
    let src = CGEventSource(stateID: .privateState)
    let lines: Int32
    if delta == 0 {
        lines = -3
    } else if abs(delta) >= 40 {
        lines = Int32(max(-20, min(20, delta / 40)))
    } else {
        lines = delta > 0 ? 1 : -1
    }
    sendMouseMove(pid: pid, pt: pt, foreground: foreground, windowNumber: windowNumber, brake: brake)
    if foreground, let b = brake, b.checkNow() != nil { return }
    usleep(16_000)
    if foreground, let b = brake, b.checkNow() != nil { return }
    if let ev = CGEvent(scrollWheelEvent2Source: src, units: .line, wheelCount: 1, wheel1: lines, wheel2: 0, wheel3: 0) {
        ev.location = pt
        tagBackgroundMouseWindow(ev, windowNumber: windowNumber, foreground: foreground)
        if foreground { brake?.beginSyntheticMouse(expectedLocation: pt) }
        deliverCGEvent(ev, pid: pid, foreground: foreground)
        if foreground { brake?.endSyntheticMouse(expectedLocation: pt) }
    }
}

struct CooperativeContext {
    let prevApp: NSRunningApplication?
    let prevCursor: CGPoint?
    let broughtForeground: Bool
    let restoreCursor: Bool
    let restoreFocus: Bool
    let targetPid: pid_t

    func restore(skipCursorWarp: Bool = false) -> (Bool, Bool) {
        var cursorRestored = false
        var focusRestored = false
        // When user physically reclaimed the mouse, never warp their cursor backward (zero tug-of-war).
        if restoreCursor && !skipCursorWarp, let pt = prevCursor {
            _ = CGWarpMouseCursorPosition(pt)
            cursorRestored = true
        }
        if broughtForeground && restoreFocus, let prev = prevApp, prev.processIdentifier != targetPid {
            let curFront = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
            if curFront == targetPid || curFront <= 0 {
                usleep(60_000)
                focusRestored = prev.activate(options: [])
            }
        }
        return (cursorRestored, focusRestored)
    }
}

func beginCooperativeForeground(pid: pid_t, row: WindowInfoRow, restoreCursor: Bool, restoreFocus: Bool) -> CooperativeContext {
    let prevApp = NSWorkspace.shared.frontmostApplication
    let prevCursor = CGEvent(source: nil)?.location
    let alreadyFront = (prevApp?.processIdentifier == pid)
    var brought = false
    if !alreadyFront {
        if let targetApp = NSRunningApplication(processIdentifier: pid) {
            brought = targetApp.activate(options: [])
        }
        if let winEl = resolveAXWindow(pid: pid, row: row) {
            _ = AXUIElementPerformAction(winEl, kAXRaiseAction as CFString)
        }
        usleep(95_000)
    }
    return CooperativeContext(
        prevApp: prevApp,
        prevCursor: prevCursor,
        broughtForeground: brought,
        restoreCursor: restoreCursor,
        restoreFocus: restoreFocus,
        targetPid: pid
    )
}

// MARK: - M4.2 Tier 1: Pure-Background AXUIElement Actions

func findLiveAXElement(
    pid: pid_t,
    row: WindowInfoRow,
    aid: String,
    name: String,
    exactOnly: Bool = false,
    requirePressable: Bool = false
) -> (AXUIElement?, String) {
    guard let winEl = resolveAXWindow(pid: pid, row: row) else { return (nil, "") }
    let targetAid = aid.trimmingCharacters(in: .whitespacesAndNewlines)
    let targetName = name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    var queue: [(AXUIElement, Int)] = [(winEl, 0)]
    var head = 0
    var visited = 0
    let deadline = Date().addingTimeInterval(2.0)
    var fuzzyMatch: (AXUIElement, String)? = nil

    while head < queue.count && visited < 1500 && Date() < deadline {
        let (el, depth) = queue[head]
        head += 1
        visited += 1
        if depth > 0 {
            let role = axString(el, kAXRoleAttribute as String)
            let subrole = axString(el, kAXSubroleAttribute as String)
            let effRole = (role == "AXSecureTextField" || subrole == "AXSecureTextField") ? "AXSecureTextField" : role
            var eligible = true
            if requirePressable {
                let acts = axActions(el)
                let canPress = acts.contains(kAXPressAction as String) || acts.contains("AXConfirm") || acts.contains("AXOpen")
                let enabled = axBool(el, kAXEnabledAttribute as String, defaultVal: true)
                eligible = canPress && enabled
            }
            if eligible && !targetAid.isEmpty {
                let elAid = axString(el, kAXIdentifierAttribute as String)
                if elAid == targetAid { return (el, effRole) }
            }
            if eligible && !targetName.isEmpty {
                let t = axString(el, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                let d = axString(el, kAXDescriptionAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                let h = axString(el, kAXHelpAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if t == targetName || d == targetName || h == targetName {
                    return (el, effRole)
                }
                if !exactOnly && fuzzyMatch == nil && ((!t.isEmpty && t.contains(targetName)) || (!d.isEmpty && d.contains(targetName))) {
                    fuzzyMatch = (el, effRole)
                }
            }
        }
        if depth < 14 {
            for child in axChildren(el) { queue.append((child, depth + 1)) }
        }
    }
    if let hit = fuzzyMatch { return (hit.0, hit.1) }
    return (nil, "")
}

func isPressableAXElement(_ el: AXUIElement) -> Bool {
    guard axBool(el, kAXEnabledAttribute as String, defaultVal: true) else { return false }
    let acts = axActions(el)
    return acts.contains(kAXPressAction as String) || acts.contains("AXConfirm") || acts.contains("AXOpen")
}

func performAXPress(_ el: AXUIElement) -> AXError {
    var axErr = AXUIElementPerformAction(el, kAXPressAction as CFString)
    if axErr != .success {
        let acts = axActions(el)
        if acts.contains("AXConfirm") {
            axErr = AXUIElementPerformAction(el, "AXConfirm" as CFString)
        } else if acts.contains("AXOpen") {
            axErr = AXUIElementPerformAction(el, "AXOpen" as CFString)
        }
    }
    return axErr
}

func rectIntersectionArea(_ a: [Int], _ b: [Int]) -> Int {
    guard a.count == 4 && b.count == 4 else { return 0 }
    let x1 = max(a[0], b[0])
    let y1 = max(a[1], b[1])
    let x2 = min(a[0] + a[2], b[0] + b[2])
    let y2 = min(a[1] + a[3], b[1] + b[3])
    if x2 <= x1 || y2 <= y1 { return 0 }
    return (x2 - x1) * (y2 - y1)
}

func frameContainsPoint(_ f: [Int], _ pt: CGPoint, margin: Double = 3.0) -> Bool {
    guard f.count == 4 && f[2] > 0 && f[3] > 0 else { return false }
    let x = Double(pt.x)
    let y = Double(pt.y)
    return x >= Double(f[0]) - margin && x <= Double(f[0] + f[2]) + margin &&
           y >= Double(f[1]) - margin && y <= Double(f[1] + f[3]) + margin
}

func findAXElementAtPoint(
    pid: pid_t,
    row: WindowInfoRow,
    absPoint: CGPoint,
    targetRect: [Int]? = nil,
    queryHint: String = "",
    requirePressable: Bool = true
) -> (AXUIElement?, [Int]?) {
    // 1. Occlusion-proof BFS spatial hit-test scoped strictly to the target window's AX tree.
    if let winEl = resolveAXWindow(pid: pid, row: row) {
        let qLower = queryHint.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        var queue: [(AXUIElement, Int)] = [(winEl, 0)]
        var head = 0
        var visited = 0
        let deadline = Date().addingTimeInterval(2.0)

        var bestEl: AXUIElement? = nil
        var bestFrame: [Int]? = nil
        var bestScore = -Double.greatestFiniteMagnitude

        while head < queue.count && visited < 1500 && Date() < deadline {
            let (el, depth) = queue[head]
            head += 1
            visited += 1
            if depth > 0, let f = axFrame(el), f[2] > 0 && f[3] > 0 {
                let isWindowSized = (f[2] >= row.bounds[2] - 4 && f[3] >= row.bounds[3] - 4)
                let containsPt = frameContainsPoint(f, absPoint, margin: 3.0)
                let overlap = (targetRect != nil) ? rectIntersectionArea(f, targetRect!) : 0
                if !isWindowSized && (containsPt || overlap > 0) {
                    let eligible = requirePressable ? isPressableAXElement(el) : axBool(el, kAXEnabledAttribute as String, defaultVal: true)
                    if eligible {
                        let area = max(1.0, Double(f[2] * f[3]))
                        var score = containsPt ? 1000.0 : 200.0
                        // Prefer the tightest matching control (e.g. 48x48 button over enclosing container).
                        score += 1_000_000.0 / (area + 100.0)
                        if overlap > 0 {
                            score += min(400.0, Double(overlap) / max(1.0, Double((targetRect?[2] ?? 1) * (targetRect?[3] ?? 1))) * 300.0)
                        }
                        let cx = Double(f[0]) + Double(f[2]) / 2.0
                        let cy = Double(f[1]) + Double(f[3]) / 2.0
                        let dist = hypot(cx - Double(absPoint.x), cy - Double(absPoint.y))
                        score -= dist * 1.5
                        if !qLower.isEmpty {
                            let t = axString(el, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                            let d = axString(el, kAXDescriptionAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                            let h = axString(el, kAXHelpAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                            if t == qLower || d == qLower || h == qLower {
                                score += 600.0
                            } else if (!t.isEmpty && t.contains(qLower)) || (!d.isEmpty && d.contains(qLower)) {
                                score += 250.0
                            }
                        }
                        if score > bestScore {
                            bestScore = score
                            bestEl = el
                            bestFrame = f
                        }
                    }
                }
            }
            if depth < 14 {
                for child in axChildren(el) { queue.append((child, depth + 1)) }
            }
        }
        if let hit = bestEl {
            return (hit, bestFrame)
        }
    }

    // 2. Fallback for deep trees (>1500 nodes / >14 levels, e.g. Chromium/Electron):
    //    direct per-PID AX hit-test with parent-chain promotion (AXStaticText -> AXButton).
    let appEl = AXUIElementCreateApplication(pid)
    _ = AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)
    var rawHit: AXUIElement? = nil
    if AXUIElementCopyElementAtPosition(appEl, Float(absPoint.x), Float(absPoint.y), &rawHit) == .success,
       let leaf = rawHit {
        var cur: AXUIElement = leaf
        for _ in 0..<5 {
            if let f = axFrame(cur), f[2] > 0 && f[3] > 0 {
                let isWindowSized = (f[2] >= row.bounds[2] - 4 && f[3] >= row.bounds[3] - 4)
                let okAction = requirePressable ? isPressableAXElement(cur) : axBool(cur, kAXEnabledAttribute as String, defaultVal: true)
                if !isWindowSized && okAction && frameContainsPoint(f, absPoint, margin: 4.0) {
                    return (cur, f)
                }
            }
            if let parentVal = axCopyAttr(cur, kAXParentAttribute as String),
               CFGetTypeID(parentVal) == AXUIElementGetTypeID() {
                cur = (parentVal as! AXUIElement)
            } else {
                break
            }
        }
    }
    return (nil, nil)
}

func handleActAX(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = paramInt(params, "pid"), let winNum = paramInt(params, "windowNumber") else {
        return ["ok": false, "errorCode": "invalid_target", "inputOccupied": false, "focusStolenByApp": false, "error": "缺少目标窗口标识"]
    }
    guard AXIsProcessTrusted() else {
        return [
            "ok": false,
            "errorCode": "accessibility_permission_required",
            "permissionRequired": "accessibility",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "permissions": permissionStatus(),
            "error": "尚未授予 Modot「辅助功能」权限，无法执行 macOS 后台控件操作；请在「系统设置 → 隐私与安全性 → 辅助功能」勾选 Modot。",
        ]
    }
    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    let action = ((params["action"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let snapVer = ((params["snapshot_version"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let elementId = ((params["element_id"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let aid = (params["aid"] as? String) ?? ""
    let name = (params["name"] as? String) ?? ""
    let value = (params["value"] as? String) ?? ""

    guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
        return ["ok": false, "errorCode": "window_closed", "inputOccupied": false, "focusStolenByApp": false, "error": "目标窗口已关闭"]
    }

    func staleSnapshotError(_ msg: String) -> [String: Any] {
        return [
            "ok": false,
            "errorCode": "stale_snapshot",
            "reason": "stale_snapshot",
            "staleSnapshot": true,
            "inputOccupied": false,
            "focusStolenByApp": false,
            "error": msg,
        ]
    }

    var targetEl: AXUIElement? = nil
    var cachedRole = ""
    if !elementId.isEmpty {
        if snapVer.isEmpty {
            return staleSnapshotError("缺少 snapshot_version，拒绝按旧 element_id 回落到最新快照；请先重新调用 desktop_observe。")
        }
        guard let snap = snapshots.get(snapVer) else {
            return staleSnapshotError("快照版本 \(snapVer) 已失效或已从缓存淘汰（或助手已重启），请先重新调用 desktop_observe。")
        }
        guard snap.pid == pid && snap.windowNumber == windowNumber else {
            return staleSnapshotError("快照版本 \(snapVer) 与当前目标窗口不匹配，请先重新调用 desktop_observe。")
        }
        guard let el = snap.elements[elementId] else {
            return staleSnapshotError("控件 \(elementId) 不属于快照 \(snapVer)，请先重新调用 desktop_observe。")
        }
        targetEl = el
        cachedRole = snap.roles[elementId] ?? ""
    } else if !snapVer.isEmpty {
        guard let snap = snapshots.get(snapVer), snap.pid == pid && snap.windowNumber == windowNumber else {
            return staleSnapshotError("快照版本 \(snapVer) 已失效或与当前目标窗口不匹配，请先重新调用 desktop_observe。")
        }
    }
    if targetEl == nil && (!aid.isEmpty || !name.isEmpty) {
        let (foundEl, foundRole) = findLiveAXElement(pid: pid, row: row, aid: aid, name: name)
        targetEl = foundEl
        cachedRole = foundRole
    }

    if targetEl == nil && action == "scroll" {
        let cx = Double(row.bounds[0]) + Double(row.bounds[2]) / 2.0
        let cy = Double(row.bounds[1]) + Double(row.bounds[3]) / 2.0
        let delta = (value.lowercased() == "up") ? 160 : -160
        sendScrollWheel(pid: pid, pt: CGPoint(x: cx, y: cy), delta: delta, foreground: false, windowNumber: windowNumber)
        return [
            "ok": true,
            "status": "control_acted",
            "action": "scroll",
            "deliveryMode": "background_pid",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "windowState": row.state,
            "overlayVisibility": overlayVisibilityForState(row.state),
            "title": row.title,
            "pointerXY": [Int(cx.rounded()), Int(cy.rounded())],
            "windowBounds": windowBoundsDict(row.bounds),
        ]
    }

    guard let el = targetEl else {
        return [
            "ok": false,
            "errorCode": "element_not_found",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "error": "未在当前窗口找到目标控件，请先重新调用 desktop_observe。",
        ]
    }

    let role = axString(el, kAXRoleAttribute as String)
    let subrole = axString(el, kAXSubroleAttribute as String)
    let isSecure = (role == "AXSecureTextField" || subrole == "AXSecureTextField" || cachedRole == "AXSecureTextField")
    if isSecure && action == "set_value" {
        return [
            "ok": false,
            "errorCode": "secure_input_protected",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "error": "目标控件为 macOS 受保护密码框（AXSecureTextField），禁止自动写入；请使用 desktop_request_input 请用户手动输入。",
        ]
    }

    if !axBool(el, kAXEnabledAttribute as String, defaultVal: true) {
        return [
            "ok": false,
            "errorCode": "control_not_actionable",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "error": "目标控件已禁用，未执行操作。",
        ]
    }

    let frontBefore = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
    var verifiedValue: String? = nil
    var valueMatched: Bool? = nil
    var axErr: AXError = .success

    switch action {
    case "invoke":
        axErr = AXUIElementPerformAction(el, kAXPressAction as CFString)
        if axErr != .success {
            let acts = axActions(el)
            if acts.contains("AXConfirm") {
                axErr = AXUIElementPerformAction(el, "AXConfirm" as CFString)
            } else if acts.contains("AXOpen") {
                axErr = AXUIElementPerformAction(el, "AXOpen" as CFString)
            }
        }
    case "toggle":
        axErr = AXUIElementPerformAction(el, kAXPressAction as CFString)
        if axErr != .success && axIsSettable(el, kAXValueAttribute as String) {
            let cur = axBool(el, kAXValueAttribute as String, defaultVal: false)
            axErr = AXUIElementSetAttributeValue(el, kAXValueAttribute as CFString, NSNumber(value: cur ? 0 : 1))
        }
        if axErr == .success {
            usleep(25_000)
            let v = axString(el, kAXValueAttribute as String)
            if !v.isEmpty { verifiedValue = v }
        }
    case "set_value":
        let settable = axIsSettable(el, kAXValueAttribute as String)
        let editableRole = (role == "AXTextField" || role == "AXTextArea" || role == "AXComboBox" || subrole == "AXSearchField")
        if !settable && !editableRole {
            return [
                "ok": false,
                "errorCode": "not_editable",
                "inputOccupied": false,
                "focusStolenByApp": false,
                "error": "该控件不是可直接设值的输入框，请先点击再输入文字。",
            ]
        }
        axErr = AXUIElementSetAttributeValue(el, kAXValueAttribute as CFString, value as CFString)
        if axErr == .attributeUnsupported || axErr == .cannotComplete {
            return [
                "ok": false,
                "errorCode": "not_editable",
                "inputOccupied": false,
                "focusStolenByApp": false,
                "error": "该控件不支持直接 AXValue 写入（AXError \(axErr.rawValue)），请改用点击后输入文字。",
            ]
        }
        if axErr == .success {
            usleep(35_000)
            let readBack = axString(el, kAXValueAttribute as String)
            verifiedValue = readBack
            valueMatched = (readBack == value)
        }
    case "select":
        if axIsSettable(el, kAXSelectedAttribute as String) {
            axErr = AXUIElementSetAttributeValue(el, kAXSelectedAttribute as CFString, kCFBooleanTrue)
        } else {
            axErr = AXUIElementPerformAction(el, kAXPressAction as CFString)
        }
    case "expand", "collapse":
        let wantOpen = (action == "expand")
        if axIsSettable(el, "AXExpanded") {
            axErr = AXUIElementSetAttributeValue(el, "AXExpanded" as CFString, wantOpen ? kCFBooleanTrue : kCFBooleanFalse)
        } else if axIsSettable(el, "AXDisclosing") {
            axErr = AXUIElementSetAttributeValue(el, "AXDisclosing" as CFString, wantOpen ? kCFBooleanTrue : kCFBooleanFalse)
        } else {
            axErr = AXUIElementPerformAction(el, kAXPressAction as CFString)
        }
    case "scroll":
        let dir = value.lowercased()
        let actName: String
        switch dir {
        case "up": actName = "AXScrollUpByPage"
        case "left": actName = "AXScrollLeftByPage"
        case "right": actName = "AXScrollRightByPage"
        default: actName = "AXScrollDownByPage"
        }
        let acts = axActions(el)
        if acts.contains(actName) {
            axErr = AXUIElementPerformAction(el, actName as CFString)
        } else {
            let f = axFrame(el) ?? row.bounds
            let pt = CGPoint(x: Double(f[0]) + Double(f[2]) / 2.0, y: Double(f[1]) + Double(f[3]) / 2.0)
            let delta = (dir == "up") ? 160 : -160
            sendScrollWheel(pid: pid, pt: pt, delta: delta, foreground: false, windowNumber: windowNumber)
            axErr = .success
        }
    default:
        return [
            "ok": false,
            "errorCode": "unsupported_ax_action",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "error": "不支持的 macOS 控件动作：\(action)",
        ]
    }

    let frontAfter = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
    let focusStolen = (frontBefore > 0 && frontAfter != frontBefore && frontAfter == pid)
    if axErr != .success {
        return [
            "ok": false,
            "errorCode": "control_not_actionable",
            "axError": Int(axErr.rawValue),
            "inputOccupied": false,
            "focusStolenByApp": focusStolen,
            "error": "AXUIElement 执行 \(action) 失败（AXError \(axErr.rawValue)），控件可能为自绘视图或不支持该动作。",
        ]
    }

    let elBounds = axFrame(el) ?? row.bounds
    let ptrXY = [elBounds[0] + elBounds[2] / 2, elBounds[1] + elBounds[3] / 2]
    let elTitle = axString(el, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
    let elDesc = axString(el, kAXDescriptionAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
    let elHelp = axString(el, kAXHelpAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
    let elAid = axString(el, kAXIdentifierAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
    let controlDisplayName = !elTitle.isEmpty ? elTitle : (!elDesc.isEmpty ? elDesc : (!elHelp.isEmpty ? elHelp : (!name.isEmpty ? name : elAid)))
    var res: [String: Any] = [
        "ok": true,
        "status": "control_acted",
        "action": action,
        "deliveryMode": "ax_background",
        "inputOccupied": false,
        "focusStolenByApp": focusStolen,
        "windowState": row.state,
        "overlayVisibility": overlayVisibilityForState(row.state),
        "title": row.title,
        "elementBounds": elBounds,
        "pointerXY": ptrXY,
        "windowBounds": windowBoundsDict(row.bounds),
    ]
    if !controlDisplayName.isEmpty { res["controlName"] = String(controlDisplayName.prefix(80)) }
    if let vv = verifiedValue { res["verifiedValue"] = vv }
    if let vm = valueMatched { res["valueMatched"] = vm }
    return res
}

// MARK: - M4.2 Tier 2/3: Raw Input Steps (CGEventPostToPid + Optional Cooperative Foreground)

struct InputStepsResult {
    let ok: Bool
    let completed: Int
    let lastPtr: [Int]?
    let errorObj: [String: Any]?
    let extra: [String: Any]
    let brakeInterrupt: MacBrakeInterrupt?
}

func stepsRequireKeyboard(_ steps: [[String: Any]]) -> Bool {
    for step in steps {
        let kind = ((step["action"] as? String) ?? (step["type"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if kind == "type_text" || kind == "paste_text" || kind == "keypress" || kind == "press_key" || kind == "hotkey" {
            return true
        }
    }
    return false
}

func executeInputSteps(
    pid: pid_t,
    row: WindowInfoRow,
    steps: [[String: Any]],
    relativeToWindow: Bool,
    foreground: Bool,
    snapshotVersion: String = "",
    brake: MacCooperativeBrake? = nil
) -> InputStepsResult {
    let originX = relativeToWindow ? Double(row.bounds[0]) : 0.0
    let originY = relativeToWindow ? Double(row.bounds[1]) : 0.0
    var lastPtr: [Int]? = nil
    var completed = 0
    var extra: [String: Any] = [:]

    for (idx, step) in steps.enumerated() {
        if foreground, let b = brake, let hit = b.checkNow() {
            return InputStepsResult(
                ok: false,
                completed: completed,
                lastPtr: lastPtr,
                errorObj: hit.asErrorDict(completedStepIndex: completed, totalSteps: steps.count),
                extra: extra,
                brakeInterrupt: hit
            )
        }
        let kind = ((step["action"] as? String) ?? (step["type"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch kind {
        case "move":
            guard let x = paramInt(step, "x"), let y = paramInt(step, "y") else {
                return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: ["ok": false, "errorCode": "invalid_step", "completedStepIndex": idx, "error": "move 缺少坐标 x/y"], extra: extra, brakeInterrupt: nil)
            }
            let pt = CGPoint(x: originX + Double(x), y: originY + Double(y))
            sendMouseMove(pid: pid, pt: pt, foreground: foreground, windowNumber: row.windowNumber, brake: brake)
            lastPtr = [Int(pt.x.rounded()), Int(pt.y.rounded())]
        case "click", "click_at", "double_click", "right_click":
            guard let x = paramInt(step, "x"), let y = paramInt(step, "y") else {
                return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: ["ok": false, "errorCode": "invalid_step", "completedStepIndex": idx, "error": "\(kind) 缺少坐标 x/y"], extra: extra, brakeInterrupt: nil)
            }
            let pt = CGPoint(x: originX + Double(x), y: originY + Double(y))
            let isRight = (kind == "right_click")
            let clicks = (kind == "double_click") ? 2 : 1
            sendMouseClick(pid: pid, pt: pt, right: isRight, clicks: clicks, foreground: foreground, windowNumber: row.windowNumber, brake: brake)
            lastPtr = [Int(pt.x.rounded()), Int(pt.y.rounded())]
        case "drag":
            let fromArr = paramIntArray(step, "from")
            let toArr = paramIntArray(step, "to")
            let fx = paramInt(step, "from_x") ?? (fromArr?.count == 2 ? fromArr![0] : nil)
            let fy = paramInt(step, "from_y") ?? (fromArr?.count == 2 ? fromArr![1] : nil)
            let tx = paramInt(step, "to_x") ?? (toArr?.count == 2 ? toArr![0] : nil)
            let ty = paramInt(step, "to_y") ?? (toArr?.count == 2 ? toArr![1] : nil)
            guard let x1 = fx, let y1 = fy, let x2 = tx, let y2 = ty else {
                return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: ["ok": false, "errorCode": "invalid_step", "completedStepIndex": idx, "error": "drag 缺少起点或终点坐标"], extra: extra, brakeInterrupt: nil)
            }
            let p1 = CGPoint(x: originX + Double(x1), y: originY + Double(y1))
            let p2 = CGPoint(x: originX + Double(x2), y: originY + Double(y2))
            let segs = paramInt(step, "steps") ?? 8
            sendMouseDrag(pid: pid, from: p1, to: p2, segments: segs, foreground: foreground, windowNumber: row.windowNumber, brake: brake)
            lastPtr = [Int(p2.x.rounded()), Int(p2.y.rounded())]
        case "scroll_at":
            let x = paramInt(step, "x") ?? (row.bounds[2] / 2)
            let y = paramInt(step, "y") ?? (row.bounds[3] / 2)
            let delta = paramInt(step, "delta") ?? -120
            let pt = CGPoint(x: originX + Double(x), y: originY + Double(y))
            sendScrollWheel(pid: pid, pt: pt, delta: delta, foreground: foreground, windowNumber: row.windowNumber, brake: brake)
            lastPtr = [Int(pt.x.rounded()), Int(pt.y.rounded())]
        case "type_text", "paste_text":
            if isSecureInputActive() {
                return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: secureInputErrorResponse(completedStepIndex: idx, totalSteps: steps.count), extra: extra, brakeInterrupt: nil)
            }
            if paramBool(step, "select_all", defaultVal: false) {
                sendKeyPress(pid: pid, keyCode: 0, flags: [.maskCommand], foreground: foreground, brake: brake)
                if foreground, let b = brake, let hit = b.checkNow() {
                    return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: hit.asErrorDict(completedStepIndex: completed, totalSteps: steps.count), extra: extra, brakeInterrupt: hit)
                }
                usleep(35_000)
            }
            let txt = (step["text"] as? String) ?? ""
            let inputMethod = (kind == "paste_text")
                ? "paste"
                : (((step["input_method"] as? String) ?? "auto").trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
            if !txt.isEmpty {
                if shouldUseClipboardPaste(txt, inputMethod: inputMethod) {
                    let pasteRes = pasteTextViaClipboard(pid: pid, text: txt, foreground: foreground, brake: brake)
                    if foreground, let b = brake, let hit = b.checkNow() {
                        return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: hit.asErrorDict(completedStepIndex: completed, totalSteps: steps.count), extra: extra, brakeInterrupt: hit)
                    }
                    if pasteRes.ok {
                        extra["inputMethodUsed"] = "paste"
                        extra["clipboardRestored"] = pasteRes.restored
                        if let skip = pasteRes.restoreSkipped {
                            extra["clipboardRestoreSkipped"] = skip
                        }
                    } else if inputMethod == "paste" {
                        return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: [
                            "ok": false,
                            "errorCode": pasteRes.error ?? "clipboard_paste_failed",
                            "completedStepIndex": idx,
                            "totalSteps": steps.count,
                            "error": "剪贴板粘贴失败（\(pasteRes.error ?? "unknown")），未执行后续步骤。",
                        ], extra: extra, brakeInterrupt: nil)
                    } else {
                        sendUnicodeText(pid: pid, text: txt, foreground: foreground, brake: brake)
                        extra["inputMethodUsed"] = "keys"
                    }
                } else {
                    sendUnicodeText(pid: pid, text: txt, foreground: foreground, brake: brake)
                    extra["inputMethodUsed"] = "keys"
                }
            }
        case "verify_input_text":
            let expectedTxt = (step["expected"] as? String) ?? (step["text"] as? String) ?? ""
            let stepElId = (step["element_id"] as? String) ?? ""
            let stepSnapVer = ((step["snapshot_version"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let effSnapVer = !stepSnapVer.isEmpty ? stepSnapVer : snapshotVersion
            let rb = readInputTextNonDestructive(
                pid: pid,
                windowNumber: row.windowNumber,
                elementId: stepElId,
                snapshotVersion: effSnapVer
            )
            if let errCode = rb.errorCode {
                var errRes: [String: Any] = [
                    "ok": false,
                    "errorCode": errCode,
                    "inputVerified": false,
                    "expectedText": expectedTxt,
                    "readbackMethod": rb.method ?? "ax_value",
                    "completedStepIndex": idx,
                    "totalSteps": steps.count,
                    "error": rb.error ?? "输入框读回失败",
                ]
                if errCode == "stale_snapshot" {
                    errRes["reason"] = "stale_snapshot"
                    errRes["staleSnapshot"] = true
                }
                return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: errRes, extra: extra, brakeInterrupt: nil)
            }
            guard let actualTxt = rb.text else {
                return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: [
                    "ok": false,
                    "status": "input_verification_failed",
                    "errorCode": "input_verification_failed",
                    "inputVerified": false,
                    "actualText": NSNull(),
                    "expectedText": expectedTxt,
                    "readbackMethod": "ax_value",
                    "verificationReason": "ax_readback_unavailable",
                    "completedStepIndex": idx,
                    "totalSteps": steps.count,
                    "error": "未能通过 Accessibility 非破坏性读回输入框内容，已拦截后续动作避免误发。",
                ], extra: extra, brakeInterrupt: nil)
            }
            let actNorm = normalizeLineEndings(actualTxt)
            let expNorm = normalizeLineEndings(expectedTxt)
            let methodName = rb.method ?? "ax_value"
            if actNorm != expNorm {
                return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: [
                    "ok": false,
                    "status": "input_verification_failed",
                    "errorCode": "input_verification_failed",
                    "inputVerified": false,
                    "actualText": actualTxt,
                    "expectedText": expectedTxt,
                    "readbackMethod": methodName,
                    "verificationReason": "text_mismatch",
                    "completedStepIndex": idx,
                    "totalSteps": steps.count,
                    "error": "发送前 AX 读回核对不一致（期望「\(String(expectedTxt.prefix(60)))」，实际「\(String(actualTxt.prefix(60)))」），已拦截后续动作避免误发。",
                ], extra: extra, brakeInterrupt: nil)
            }
            extra["inputVerified"] = true
            extra["actualText"] = actualTxt
            extra["expectedText"] = expectedTxt
            extra["readbackMethod"] = methodName
        case "keypress", "press_key", "hotkey":
            if isSecureInputActive() {
                return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: secureInputErrorResponse(completedStepIndex: idx, totalSteps: steps.count), extra: extra, brakeInterrupt: nil)
            }
            let rawKey = (step["key"] as? String) ?? (step["keys"] as? String) ?? ""
            let rawCtrl = paramBool(step, "raw_ctrl", defaultVal: false)
            guard let (code, flags) = parseKeyCombo(rawKey, rawCtrl: rawCtrl) else {
                return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: ["ok": false, "errorCode": "unknown_key", "completedStepIndex": idx, "error": "未识别按键：\(rawKey)"], extra: extra, brakeInterrupt: nil)
            }
            sendKeyPress(pid: pid, keyCode: code, flags: flags, foreground: foreground, brake: brake)
        case "wait_ms":
            let ms = max(0, min(5000, paramInt(step, "ms") ?? 100))
            if foreground, let b = brake {
                var remaining = ms
                while remaining > 0 {
                    if b.checkNow() != nil { break }
                    let chunk = min(20, remaining)
                    usleep(useconds_t(chunk * 1000))
                    remaining -= chunk
                }
            } else {
                usleep(useconds_t(ms * 1000))
            }
        default:
            return InputStepsResult(ok: false, completed: completed, lastPtr: lastPtr, errorObj: ["ok": false, "errorCode": "unsupported_input_step", "completedStepIndex": idx, "error": "不支持的键鼠动作：\(kind)"], extra: extra, brakeInterrupt: nil)
        }
        if foreground, let b = brake, let hit = b.checkNow() {
            return InputStepsResult(
                ok: false,
                completed: completed,
                lastPtr: lastPtr,
                errorObj: hit.asErrorDict(completedStepIndex: completed, totalSteps: steps.count),
                extra: extra,
                brakeInterrupt: hit
            )
        }
        completed = idx + 1
    }
    return InputStepsResult(ok: true, completed: completed, lastPtr: lastPtr, errorObj: nil, extra: extra, brakeInterrupt: nil)
}

func validateCoordinateSnapshot(_ params: [String: Any], row: WindowInfoRow) -> [String: Any]? {
    let version = ((params["snapshot_version"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    if version.isEmpty { return nil }
    guard let snap = snapshots.get(version), snap.pid == row.pid, snap.windowNumber == row.windowNumber,
          abs(snap.bounds[2] - row.bounds[2]) <= 24, abs(snap.bounds[3] - row.bounds[3]) <= 24 else {
        return ["ok": false, "errorCode": "stale_snapshot", "reason": "stale_snapshot", "staleSnapshot": true,
                "inputOccupied": false, "focusStolenByApp": false, "error": "快照失效、目标不匹配或窗口尺寸已变化，请重新调用 desktop_observe。"]
    }
    return nil
}

func handleActInput(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = paramInt(params, "pid"), let winNum = paramInt(params, "windowNumber") else {
        return ["ok": false, "errorCode": "invalid_target", "inputOccupied": false, "focusStolenByApp": false, "error": "缺少目标窗口标识"]
    }
    guard AXIsProcessTrusted() else {
        return [
            "ok": false,
            "errorCode": "accessibility_permission_required",
            "permissionRequired": "accessibility",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "permissions": permissionStatus(),
            "error": "尚未授予 Modot「辅助功能」权限，无法向 macOS 应用投递键鼠事件；请在「系统设置 → 隐私与安全性 → 辅助功能」勾选 Modot。",
        ]
    }
    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    let steps = (params["steps"] as? [[String: Any]]) ?? []
    guard !steps.isEmpty else {
        return ["ok": false, "errorCode": "invalid_arguments", "inputOccupied": false, "focusStolenByApp": false, "error": "缺少待执行的输入步骤 steps"]
    }
    guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
        return ["ok": false, "errorCode": "window_closed", "inputOccupied": false, "focusStolenByApp": false, "error": "目标窗口已关闭"]
    }
    if let stale = validateCoordinateSnapshot(params, row: row) { return stale }

    let snapVer = ((params["snapshot_version"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let relToWin = paramBool(params, "relative_to_window", defaultVal: true)
    let restoreCursor = paramBool(params, "restore_cursor", defaultVal: true)
    let restoreFocus = paramBool(params, "restore_focus", defaultVal: true)
    let forceForeground = paramBool(params, "force_foreground", defaultVal: false)
    let respectUserIdle = paramBool(params, "respect_user_idle", defaultVal: true)
    let enablePhysicalBrake = paramBool(params, "enable_physical_brake", defaultVal: true)
    let mouseIdleMs = paramInt(params, "mouse_idle_ms") ?? paramInt(params, "idle_wait_ms") ?? 450
    let keyIdleMs = paramInt(params, "key_idle_ms") ?? paramInt(params, "typing_idle_ms") ?? 950
    let maxWaitMs = paramInt(params, "max_wait_ms") ?? 6000

    // Non-focus-stealing Tier 1B for single left click_at: if a pressable AX control sits at that coordinate,
    // trigger pure-background AXPress instead of mouse CGEvent (works even on 100% occluded windows).
    if !forceForeground && steps.count == 1,
       let kind = ((steps[0]["action"] as? String) ?? (steps[0]["type"] as? String))?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
       (kind == "click" || kind == "click_at"),
       let sx = paramInt(steps[0], "x"), let sy = paramInt(steps[0], "y") {
        let originX = relToWin ? Double(row.bounds[0]) : 0.0
        let originY = relToWin ? Double(row.bounds[1]) : 0.0
        let absPt = CGPoint(x: originX + Double(sx), y: originY + Double(sy))
        let hitRect = [Int(absPt.x.rounded()) - 4, Int(absPt.y.rounded()) - 4, 8, 8]
        let (axHitOpt, axFrameOpt) = findAXElementAtPoint(pid: pid, row: row, absPoint: absPt, targetRect: hitRect, requirePressable: true)
        if let axHit = axHitOpt {
            let frontBefore = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
            let axErr = performAXPress(axHit)
            if axErr == .success {
                let frontAfter = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
                let focusStolen = (frontBefore > 0 && frontAfter != frontBefore && frontAfter == pid)
                let elBounds = axFrameOpt ?? axFrame(axHit) ?? row.bounds
                let elTitle = axString(axHit, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
                let elDesc = axString(axHit, kAXDescriptionAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
                let ctrlName = !elTitle.isEmpty ? elTitle : elDesc
                var axRes: [String: Any] = [
                    "ok": true,
                    "status": "completed_by_ax_background",
                    "deliveryMode": "ax_background",
                    "locator": "coordinate_ax_hit",
                    "inputOccupied": false,
                    "focusStolenByApp": focusStolen,
                    "broughtToForeground": false,
                    "windowState": row.state,
                    "overlayVisibility": overlayVisibilityForState(row.state),
                    "completedStepIndex": 1,
                    "totalSteps": 1,
                    "title": row.title,
                    "elementBounds": elBounds,
                    "pointerXY": [Int(absPt.x.rounded()), Int(absPt.y.rounded())],
                    "windowBounds": windowBoundsDict(row.bounds),
                ]
                if !ctrlName.isEmpty { axRes["controlName"] = String(ctrlName.prefix(80)) }
                return axRes
            }
        }
    }

    // Fail fast before activating foreground if Secure Input is already active and steps include keyboard/text input.
    if stepsRequireKeyboard(steps) && isSecureInputActive() {
        return secureInputErrorResponse(completedStepIndex: 0, totalSteps: steps.count)
    }

    // Default to Tier 2 pure-background CGEventPostToPid; only use Tier 3 foreground if explicitly requested.
    var coopCtx: CooperativeContext? = nil
    var coopBrake: MacCooperativeBrake? = nil
    var waitedIdleMs = 0
    if forceForeground {
        if respectUserIdle {
            let idleRes = MacCooperativeBrake.waitForUserIdle(
                mouseIdleMs: mouseIdleMs,
                keyIdleMs: keyIdleMs,
                maxWaitMs: maxWaitMs
            )
            waitedIdleMs = idleRes.waitedMs
            if !idleRes.idle {
                return idleWaitErrorResponse(idleRes, completedStepIndex: 0, totalSteps: steps.count)
            }
        }
        coopCtx = beginCooperativeForeground(pid: pid, row: row, restoreCursor: restoreCursor, restoreFocus: restoreFocus)
        if enablePhysicalBrake {
            let brake = MacCooperativeBrake()
            brake.start()
            coopBrake = brake
        }
    }
    defer {
        coopBrake?.stop()
    }

    let stepRes = executeInputSteps(
        pid: pid,
        row: row,
        steps: steps,
        relativeToWindow: relToWin,
        foreground: forceForeground,
        snapshotVersion: snapVer,
        brake: coopBrake
    )

    let brakeHit = stepRes.brakeInterrupt ?? coopBrake?.currentInterrupt()
    coopBrake?.stop()

    var cursorRestored = false
    var focusRestored = false
    if let ctx = coopCtx {
        let skipWarp = brakeHit?.isMouseReclaim ?? false
        (cursorRestored, focusRestored) = ctx.restore(skipCursorWarp: skipWarp)
    }

    if let hit = brakeHit {
        return hit.asErrorDict(
            completedStepIndex: stepRes.completed,
            totalSteps: steps.count,
            broughtForeground: coopCtx?.broughtForeground ?? false,
            cursorRestored: cursorRestored,
            focusRestored: focusRestored,
            waitedIdleMs: waitedIdleMs
        )
    }

    if !stepRes.ok, var err = stepRes.errorObj {
        err["inputOccupied"] = forceForeground
        err["focusStolenByApp"] = coopCtx?.broughtForeground ?? false
        if cursorRestored { err["cursorRestored"] = true }
        if focusRestored { err["focusRestored"] = true }
        return err
    }

    let broughtFg = coopCtx?.broughtForeground ?? false
    var res: [String: Any] = [
        "ok": true,
        "status": forceForeground ? "completed_by_foreground_input" : "completed_by_background_pid",
        "deliveryMode": forceForeground ? "cooperative_foreground" : "background_pid",
        "inputOccupied": forceForeground,
        "focusStolenByApp": broughtFg,
        "broughtToForeground": broughtFg,
        "windowState": row.state,
        "overlayVisibility": overlayVisibilityForState(row.state),
        "completedStepIndex": stepRes.completed,
        "totalSteps": steps.count,
        "title": row.title,
        "windowBounds": windowBoundsDict(row.bounds),
    ]
    for (k, v) in stepRes.extra { res[k] = v }
    if let p = stepRes.lastPtr { res["pointerXY"] = p }
    if cursorRestored { res["cursorRestored"] = true }
    if focusRestored { res["focusRestored"] = true }
    if waitedIdleMs > 0 { res["waitedIdleMs"] = waitedIdleMs }
    return res
}

// MARK: - M4.2 Vision OCR Matching, Click Text & Scroll Read

func matchOCRLines(_ lines: [[String: Any]], query: String, regionBounds: [Int]?, exact: Bool) -> [[String: Any]] {
    let q = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    guard !q.isEmpty else { return [] }
    var hits: [[String: Any]] = []
    for line in lines {
        guard let rawText = line["text"] as? String,
              let bounds = line["bounds"] as? [Int], bounds.count == 4,
              let center = line["center"] as? [Int], center.count == 2 else { continue }
        if let reg = regionBounds, reg.count == 4 {
            if center[0] < reg[0] || center[0] > reg[0] + reg[2] || center[1] < reg[1] || center[1] > reg[1] + reg[3] {
                continue
            }
        }
        let lower = rawText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let score: Double
        if lower == q {
            score = 100.0
        } else if exact {
            continue
        } else if lower.hasPrefix(q) || lower.hasSuffix(q) {
            score = 86.0 - min(12.0, Double(max(0, lower.count - q.count)) * 0.5)
        } else if lower.contains(q) {
            score = 72.0 - min(18.0, Double(max(0, lower.count - q.count)) * 0.4)
        } else {
            continue
        }
        hits.append([
            "text": rawText,
            "matchedText": query,
            "bounds": bounds,
            "center": center,
            "score": score,
        ])
    }
    hits.sort { a, b in
        let sa = (a["score"] as? Double) ?? 0.0
        let sb = (b["score"] as? Double) ?? 0.0
        if abs(sa - sb) > 0.01 { return sa > sb }
        let ab = (a["bounds"] as? [Int]) ?? [0, 0, 0, 0]
        let bb = (b["bounds"] as? [Int]) ?? [0, 0, 0, 0]
        if abs(ab[1] - bb[1]) > 8 { return ab[1] < bb[1] }
        return ab[0] < bb[0]
    }
    return hits
}

func handleActClickText(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = paramInt(params, "pid"), let winNum = paramInt(params, "windowNumber") else {
        return ["ok": false, "errorCode": "invalid_target", "inputOccupied": false, "focusStolenByApp": false, "error": "缺少目标窗口标识"]
    }
    let perms = permissionStatus()
    if !((perms["accessibility"] as? Bool) ?? false) {
        return [
            "ok": false,
            "errorCode": "accessibility_permission_required",
            "permissionRequired": "accessibility",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "permissions": perms,
            "error": "尚未授予 Modot「辅助功能」权限，无法执行点击文字；请在「系统设置 → 隐私与安全性 → 辅助功能」勾选 Modot。",
        ]
    }
    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    let query = ((params["text"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    guard !query.isEmpty else {
        return ["ok": false, "errorCode": "invalid_arguments", "inputOccupied": false, "focusStolenByApp": false, "error": "click_text 需要指定目标文字 text"]
    }
    guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
        return ["ok": false, "errorCode": "window_closed", "inputOccupied": false, "focusStolenByApp": false, "error": "目标窗口已关闭"]
    }
    if let stale = validateCoordinateSnapshot(params, row: row) { return stale }

    let action = ((params["action"] as? String) ?? "click_text").lowercased()
    let textToType = (params["type_text"] as? String) ?? ""
    let pressEnter = paramBool(params, "press_enter", defaultVal: false)
    let selectAll = paramBool(params, "select_all", defaultVal: false)
    let inputMethod = ((params["input_method"] as? String) ?? "auto").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let verifyBeforeEnter: Bool = (params["verify_before_enter"] != nil)
        ? paramBool(params, "verify_before_enter", defaultVal: true)
        : (pressEnter && !textToType.isEmpty)
    let regionBounds = paramIntArray(params, "region_bounds")
    let occurrence = paramInt(params, "occurrence")
    let exact = paramBool(params, "exact", defaultVal: false)
    // Strict non-focus-stealing policy on macOS: never auto-activate target apps unless explicitly opted in.
    let autoForeground = paramBool(params, "auto_foreground", defaultVal: false)
    let verifyVisual = paramBool(params, "verify_visual_change", defaultVal: true)
    let restoreCursor = paramBool(params, "restore_cursor", defaultVal: true)
    let restoreFocus = paramBool(params, "restore_focus", defaultVal: true)
    let respectUserIdle = paramBool(params, "respect_user_idle", defaultVal: true)
    let enablePhysicalBrake = paramBool(params, "enable_physical_brake", defaultVal: true)
    let mouseIdleMs = paramInt(params, "mouse_idle_ms") ?? paramInt(params, "idle_wait_ms") ?? 450
    let keyIdleMs = paramInt(params, "key_idle_ms") ?? paramInt(params, "typing_idle_ms") ?? 950
    let maxWaitMs = paramInt(params, "max_wait_ms") ?? 6000
    let preferVisualOnly = paramBool(params, "prefer_visual_only", defaultVal: false)
    let hasTextInput = !textToType.isEmpty || pressEnter || selectAll

    // Codex-style AX-First Tier 1: for plain click_text without region/occurrence/typing constraints,
    // match a pressable AX control and perform pure-background AXPress (0ms capture, 0 focus steal, works when occluded).
    if action == "click_text" && !hasTextInput && !preferVisualOnly && regionBounds == nil && occurrence == nil {
        let (axElOpt, _) = findLiveAXElement(pid: pid, row: row, aid: "", name: query, exactOnly: exact, requirePressable: true)
        if let axEl = axElOpt, let absBounds = axFrame(axEl), absBounds[2] > 0 && absBounds[3] > 0 {
            let frontBefore = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
            var axErr = AXUIElementPerformAction(axEl, kAXPressAction as CFString)
            if axErr != .success {
                let acts = axActions(axEl)
                if acts.contains("AXConfirm") {
                    axErr = AXUIElementPerformAction(axEl, "AXConfirm" as CFString)
                } else if acts.contains("AXOpen") {
                    axErr = AXUIElementPerformAction(axEl, "AXOpen" as CFString)
                }
            }
            if axErr == .success {
                let frontAfter = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
                let focusStolen = (frontBefore > 0 && frontAfter != frontBefore && frontAfter == pid)
                let axTitle = axString(axEl, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
                let axDesc = axString(axEl, kAXDescriptionAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
                let matchedLabel = !axTitle.isEmpty ? axTitle : (!axDesc.isEmpty ? axDesc : query)
                let relBounds = [max(0, absBounds[0] - row.bounds[0]), max(0, absBounds[1] - row.bounds[1]), absBounds[2], absBounds[3]]
                let relCenter = [relBounds[0] + relBounds[2] / 2, relBounds[1] + relBounds[3] / 2]
                let absPtr = [absBounds[0] + absBounds[2] / 2, absBounds[1] + absBounds[3] / 2]
                return [
                    "ok": true,
                    "status": "clicked_live_text",
                    "deliveryMode": "ax_background",
                    "locator": "ax_semantic",
                    "liveVerified": true,
                    "screenChanged": true,
                    "inputOccupied": false,
                    "focusStolenByApp": focusStolen,
                    "broughtToForeground": focusStolen,
                    "windowState": row.state,
                    "overlayVisibility": overlayVisibilityForState(row.state),
                    "matchedText": query,
                    "controlName": String(matchedLabel.prefix(80)),
                    "lineText": String(matchedLabel.prefix(80)),
                    "relativeBounds": relBounds,
                    "relativeCenter": relCenter,
                    "elementBounds": absBounds,
                    "pointerXY": absPtr,
                    "title": row.title,
                    "windowBounds": windowBoundsDict(row.bounds),
                    "ocrElapsedMs": 0,
                ]
            }
        }
    }

    if !((perms["screenRecording"] as? Bool) ?? false) {
        return [
            "ok": false,
            "errorCode": "screen_recording_permission_required",
            "permissionRequired": "screen_recording",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "permissions": perms,
            "error": "尚未授予 Modot「屏幕录制」权限，无法抓取单窗画面进行 Vision OCR 定位；请在「系统设置 → 隐私与安全性 → 屏幕录制」勾选 Modot。",
        ]
    }

    let tOcr = Date()
    let normRegion: [Int]? = (regionBounds?.count == 4) ? normalizeRegionBounds(regionBounds!, winBounds: row.bounds) : nil
    let (fullImgOpt, capErr, capEngine, imgStats) = captureWindowCGImage(
        windowNumber: windowNumber,
        maxWidth: 0,
        timeoutSeconds: 4.0,
        windowBounds: row.bounds
    )
    guard let fullImg = fullImgOpt else {
        let errStr = capErr ?? "capture_failed"
        let code = errStr.hasPrefix("screen_capture_timeout") ? "screen_capture_timeout" : (errStr == "capture_blank_frame" ? "capture_blank_frame" : errStr)
        var failRes: [String: Any] = [
            "ok": false,
            "errorCode": code,
            "sckTimedOut": errStr.hasPrefix("screen_capture_timeout"),
            "inputOccupied": false,
            "focusStolenByApp": false,
            "error": "无法抓取窗口画面：\(errStr)",
        ]
        if let st = imgStats { failRes["imageStats"] = st.asDict() }
        return failRes
    }
    var ocrImg = fullImg
    var originX = 0.0
    var originY = 0.0
    var refW = Double(row.bounds[2])
    var refH = Double(row.bounds[3])
    if let reg = normRegion, reg.count == 4, let cropped = cropImage(fullImg, winBounds: row.bounds, crop: reg) {
        ocrImg = cropped
        originX = Double(reg[0])
        originY = Double(reg[1])
        refW = Double(reg[2])
        refH = Double(reg[3])
    }
    let ocrFirst = runVisionOCR(ocrImg, originX: originX, originY: originY, refW: refW, refH: refH, subQuery: query)
    var ocrLines = ocrFirst.0
    var ocrErr = ocrFirst.2
    var ocrPasses = ocrFirst.3
    var hits = matchOCRLines(ocrLines, query: query, regionBounds: normRegion, exact: exact)
    // If initial language-corrected OCR found lines but missed a short token/digit (e.g. "5", "+"), run a no-language-correction pass.
    if hits.isEmpty && ocrPasses == 1 {
        ocrPasses += 1
        let flatImg = flattenOpaqueRGB(ocrImg)
        let (obsNoLc, errNoLc) = performVisionOCR(flatImg, accurate: true, languageCorrection: false)
        if errNoLc != nil { ocrErr = errNoLc }
        let (altLines, _) = observationsToOCRLines(obsNoLc, originX: originX, originY: originY, refW: refW, refH: refH, subQuery: query)
        let altHits = matchOCRLines(altLines, query: query, regionBounds: normRegion, exact: exact)
        if !altHits.isEmpty {
            ocrLines = altLines
            hits = altHits
        } else if ocrLines.isEmpty && !altLines.isEmpty {
            ocrLines = altLines
        }
    }
    var locatorMode = "vision_ocr"
    // Only when live capture + Vision OCR succeeded (ocrLines non-empty) yet missed a stylized glyph/digit on a native app,
    // allow matching a visible AX control by exact/substring name without masking broken capture/OCR pipelines.
    if hits.isEmpty && !ocrLines.isEmpty && normRegion == nil && AXIsProcessTrusted() {
        let (axElOpt, _) = findLiveAXElement(pid: pid, row: row, aid: "", name: query)
        if let axEl = axElOpt, let f = axFrame(axEl), f[2] > 0 && f[3] > 0 {
            let rx = max(0, f[0] - row.bounds[0])
            let ry = max(0, f[1] - row.bounds[1])
            let axTitle = axString(axEl, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
            let axDesc = axString(axEl, kAXDescriptionAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
            let matchedLabel = !axTitle.isEmpty ? axTitle : (!axDesc.isEmpty ? axDesc : query)
            hits = [[
                "text": matchedLabel,
                "matchedText": query,
                "bounds": [rx, ry, f[2], f[3]],
                "center": [rx + f[2] / 2, ry + f[3] / 2],
                "score": 95.0,
            ]]
            locatorMode = "ax_text_fallback"
        }
    }
    let ocrMs = Int(Date().timeIntervalSince(tOcr) * 1000)
    if hits.isEmpty {
        let sample = ocrLines.prefix(20).compactMap { $0["text"] as? String }
        var failRes: [String: Any] = [
            "ok": false,
            "errorCode": "text_not_found",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "captureEngine": capEngine,
            "imageSize": [ocrImg.width, ocrImg.height],
            "ocrLineCount": ocrLines.count,
            "ocrPasses": ocrPasses,
            "ocrElapsedMs": ocrMs,
            "visibleSample": sample,
            "error": "当前实时画面未找到文字「\(query)」，未执行点击。",
        ]
        if let st = imgStats { failRes["imageStats"] = st.asDict() }
        if let oe = ocrErr { failRes["ocrError"] = oe }
        return failRes
    }

    let chosen: [String: Any]
    if let occ = occurrence {
        if occ < 0 || occ >= hits.count {
            return [
                "ok": false,
                "errorCode": "occurrence_out_of_range",
                "inputOccupied": false,
                "focusStolenByApp": false,
                "candidateCount": hits.count,
                "error": "occurrence=\(occ) 超出范围，当前共找到 \(hits.count) 处「\(query)」。",
            ]
        }
        chosen = hits[occ]
    } else if hits.count > 1,
              let s0 = hits[0]["score"] as? Double, let s1 = hits[1]["score"] as? Double, (s0 - s1) < 8.0,
              let c0 = hits[0]["center"] as? [Int], let c1 = hits[1]["center"] as? [Int],
              (abs(c0[0] - c1[0]) > 24 || abs(c0[1] - c1[1]) > 12) {
        let cands: [[String: Any]] = hits.prefix(8).enumerated().map { idx, h in
            [
                "index": idx,
                "text": (h["text"] as? String) ?? "",
                "bounds": (h["bounds"] as? [Int]) ?? [Int](),
                "center": (h["center"] as? [Int]) ?? [Int](),
            ]
        }
        return [
            "ok": false,
            "errorCode": "text_ambiguous",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "candidates": cands,
            "error": "当前画面找到多处「\(query)」，请通过 region_bounds 或 occurrence（从 0 开始）明确指定目标。",
        ]
    } else {
        chosen = hits[0]
    }

    let relCenter = (chosen["center"] as? [Int]) ?? [row.bounds[2] / 2, row.bounds[3] / 2]
    let relBounds = (chosen["bounds"] as? [Int]) ?? [0, 0, 0, 0]
    let absBounds = [row.bounds[0] + relBounds[0], row.bounds[1] + relBounds[1], relBounds[2], relBounds[3]]
    let absPtr = [row.bounds[0] + relCenter[0], row.bounds[1] + relCenter[1]]

    // Tier 1B (Visual OCR -> AX Spatial Hit-Test): after Vision OCR locates the text (including region_bounds /
    // occurrence), trigger the underlying pressable AX control via pure-background AXPress (0 focus steal, works occluded).
    if action == "click_text" && !hasTextInput && AXIsProcessTrusted() {
        let absPt = CGPoint(x: Double(absPtr[0]), y: Double(absPtr[1]))
        let (axHitOpt, axFrameOpt) = findAXElementAtPoint(
            pid: pid,
            row: row,
            absPoint: absPt,
            targetRect: absBounds,
            queryHint: query,
            requirePressable: true
        )
        if let axHit = axHitOpt {
            let frontBefore = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
            let axActionAt = Date()
            let axErr = performAXPress(axHit)
            if axErr == .success {
                let frontAfter = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
                let focusStolen = (frontBefore > 0 && frontAfter != frontBefore && frontAfter == pid)
                let hitBounds = axFrameOpt ?? axFrame(axHit) ?? absBounds
                let hitRelBounds = [max(0, hitBounds[0] - row.bounds[0]), max(0, hitBounds[1] - row.bounds[1]), hitBounds[2], hitBounds[3]]
                let hitRelCenter = [hitRelBounds[0] + hitRelBounds[2] / 2, hitRelBounds[1] + hitRelBounds[3] / 2]
                let hitAbsPtr = [hitBounds[0] + hitBounds[2] / 2, hitBounds[1] + hitBounds[3] / 2]
                let axTitle = axString(axHit, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
                let axDesc = axString(axHit, kAXDescriptionAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
                let matchedLabel = !axTitle.isEmpty ? axTitle : (!axDesc.isEmpty ? axDesc : ((chosen["text"] as? String) ?? query))
                var screenChangedAx = true
                if verifyVisual {
                    usleep(120_000)
                    let (afterAxImg, _, _, _) = captureWindowCGImage(
                        windowNumber: windowNumber,
                        maxWidth: 0,
                        timeoutSeconds: 2.5,
                        minCapturedAt: axActionAt,
                        windowBounds: row.bounds
                    )
                    if afterAxImg != nil {
                        screenChangedAx = imagesVisuallyDifferentDebounced(
                            windowNumber: windowNumber,
                            baseline: fullImg,
                            initialAfter: afterAxImg,
                            windowBounds: row.bounds,
                            settleMs: 60
                        )
                    }
                }
                return [
                    "ok": true,
                    "status": "clicked_live_text",
                    "deliveryMode": "ax_background",
                    "captureEngine": capEngine,
                    "locator": "vision_ocr_ax_hit",
                    "ocrLineCount": ocrLines.count,
                    "liveVerified": true,
                    "screenChanged": screenChangedAx,
                    "inputOccupied": false,
                    "focusStolenByApp": focusStolen,
                    "broughtToForeground": false,
                    "windowState": row.state,
                    "overlayVisibility": overlayVisibilityForState(row.state),
                    "matchedText": (chosen["matchedText"] as? String) ?? query,
                    "controlName": String(matchedLabel.prefix(80)),
                    "lineText": (chosen["text"] as? String) ?? String(matchedLabel.prefix(80)),
                    "relativeBounds": hitRelBounds,
                    "relativeCenter": hitRelCenter,
                    "elementBounds": hitBounds,
                    "pointerXY": hitAbsPtr,
                    "title": row.title,
                    "windowBounds": windowBoundsDict(row.bounds),
                    "ocrElapsedMs": ocrMs,
                ]
            }
        }
    }

    let clickKind: String
    switch action {
    case "double_click_text": clickKind = "double_click"
    case "right_click_text": clickKind = "right_click"
    default: clickKind = "click_at"
    }

    if hasTextInput && isSecureInputActive() {
        return secureInputErrorResponse()
    }

    // Phase 1: Execute click ONLY and verify it was accepted BEFORE typing or pressing Enter!
    let clickOnlySteps: [[String: Any]] = [["action": clickKind, "x": relCenter[0], "y": relCenter[1]]]
    let focusedBeforeClick: AXUIElement? = hasTextInput ? copyFocusedAXElement(pid: pid) : nil
    let bgClickAt = Date()
    _ = executeInputSteps(pid: pid, row: row, steps: clickOnlySteps, relativeToWindow: true, foreground: false)

    var coopCtx: CooperativeContext? = nil
    var coopBrake: MacCooperativeBrake? = nil
    defer {
        coopBrake?.stop()
    }
    var usedForeground = false
    var broughtFg = false
    var cursorRestored = false
    var focusRestored = false
    var waitedIdleMs = 0
    var screenChanged = true
    var afterClickImg: CGImage? = nil

    if verifyVisual || hasTextInput {
        usleep(150_000)
        if verifyVisual {
            let (capImg, _, _, _) = captureWindowCGImage(
                windowNumber: windowNumber,
                maxWidth: 0,
                timeoutSeconds: 4.0,
                minCapturedAt: bgClickAt,
                windowBounds: row.bounds
            )
            afterClickImg = capImg
            screenChanged = imagesVisuallyDifferentDebounced(
                windowNumber: windowNumber,
                baseline: fullImg,
                initialAfter: capImg,
                windowBounds: row.bounds,
                settleMs: 60
            )
        }
        var focusConfirmed = false
        if hasTextInput && AXIsProcessTrusted() {
            let focusedAfterClick = copyFocusedAXElement(pid: pid)
            focusConfirmed = didClickFocusEditableControl(
                before: focusedBeforeClick,
                after: focusedAfterClick,
                absPtr: absPtr,
                absBounds: absBounds
            )
        }
        let clickAccepted = (!verifyVisual) || screenChanged || focusConfirmed
        if !clickAccepted {
            if autoForeground {
                // Explicit opt-in only: caller explicitly passed auto_foreground=true.
                if respectUserIdle {
                    let idleRes = MacCooperativeBrake.waitForUserIdle(
                        mouseIdleMs: mouseIdleMs,
                        keyIdleMs: keyIdleMs,
                        maxWaitMs: maxWaitMs
                    )
                    waitedIdleMs = idleRes.waitedMs
                    if !idleRes.idle {
                        return idleWaitErrorResponse(idleRes, completedStepIndex: 0)
                    }
                }
                let ctx = beginCooperativeForeground(pid: pid, row: row, restoreCursor: restoreCursor, restoreFocus: restoreFocus)
                coopCtx = ctx
                usedForeground = true
                broughtFg = ctx.broughtForeground
                if enablePhysicalBrake {
                    let brake = MacCooperativeBrake()
                    brake.start()
                    coopBrake = brake
                }
                let fgClickAt = Date()
                let fgClickRes = executeInputSteps(
                    pid: pid,
                    row: row,
                    steps: clickOnlySteps,
                    relativeToWindow: true,
                    foreground: true,
                    brake: coopBrake
                )
                if let hit = fgClickRes.brakeInterrupt ?? coopBrake?.currentInterrupt() {
                    coopBrake?.stop()
                    let (cr, fr) = ctx.restore(skipCursorWarp: hit.isMouseReclaim)
                    var intRes = hit.asErrorDict(
                        completedStepIndex: fgClickRes.completed,
                        broughtForeground: broughtFg,
                        cursorRestored: cr,
                        focusRestored: fr,
                        waitedIdleMs: waitedIdleMs
                    )
                    intRes["pressedEnter"] = false
                    return intRes
                }
                usleep(120_000)
                if let hit = coopBrake?.checkNow() {
                    coopBrake?.stop()
                    let (cr, fr) = ctx.restore(skipCursorWarp: hit.isMouseReclaim)
                    var intRes = hit.asErrorDict(
                        completedStepIndex: fgClickRes.completed,
                        broughtForeground: broughtFg,
                        cursorRestored: cr,
                        focusRestored: fr,
                        waitedIdleMs: waitedIdleMs
                    )
                    intRes["pressedEnter"] = false
                    return intRes
                }
                if verifyVisual {
                    let (fgImg, _, _, _) = captureWindowCGImage(
                        windowNumber: windowNumber,
                        maxWidth: 0,
                        timeoutSeconds: 4.0,
                        minCapturedAt: fgClickAt,
                        windowBounds: row.bounds
                    )
                    afterClickImg = fgImg
                    screenChanged = imagesVisuallyDifferentDebounced(
                        windowNumber: windowNumber,
                        baseline: fullImg,
                        initialAfter: fgImg,
                        windowBounds: row.bounds,
                        settleMs: 60
                    )
                }
            } else {
                // Strict non-focus-stealing policy: reject IMMEDIATELY BEFORE typing or pressing Enter!
                return [
                    "ok": false,
                    "errorCode": "background_click_rejected",
                    "deliveryMode": "background_pid",
                    "captureEngine": capEngine,
                    "locator": locatorMode,
                    "ocrLineCount": ocrLines.count,
                    "liveVerified": true,
                    "screenChanged": false,
                    "inputOccupied": false,
                    "focusStolenByApp": false,
                    "broughtToForeground": false,
                    "windowState": row.state,
                    "overlayVisibility": overlayVisibilityForState(row.state),
                    "matchedText": (chosen["matchedText"] as? String) ?? query,
                    "lineText": (chosen["text"] as? String) ?? "",
                    "relativeBounds": relBounds,
                    "relativeCenter": relCenter,
                    "elementBounds": absBounds,
                    "pointerXY": absPtr,
                    "title": row.title,
                    "windowBounds": windowBoundsDict(row.bounds),
                    "ocrElapsedMs": ocrMs,
                    "error": "已在后台通过 Vision OCR 定位到「\(query)」并尝试无焦点点击，但目标未产生焦点或视觉响应（已中止后续输入与回车）；按严格不抢焦点策略未切前台。请改用 desktop_observe 读取控件树后执行操作，或由用户手动点击。",
                ]
            }
        }
    }

    // Phase 2: Text input + AX readback verify BEFORE sending Enter!
    var inputExtra: [String: Any] = [:]
    var didPressEnter = false

    if hasTextInput {
        if isSecureInputActive() {
            let skipWarp = coopBrake?.currentInterrupt()?.isMouseReclaim ?? false
            coopBrake?.stop()
            if let ctx = coopCtx {
                _ = ctx.restore(skipCursorWarp: skipWarp)
            }
            return secureInputErrorResponse()
        }
        var typeSteps: [[String: Any]] = [["action": "wait_ms", "ms": 80]]
        if selectAll {
            typeSteps.append(["action": "keypress", "key": "cmd+a"])
            typeSteps.append(["action": "wait_ms", "ms": 40])
        }
        if !textToType.isEmpty {
            typeSteps.append(["action": "type_text", "text": textToType, "input_method": inputMethod])
        }
        let typeAt = Date()
        let typeRes = executeInputSteps(
            pid: pid,
            row: row,
            steps: typeSteps,
            relativeToWindow: true,
            foreground: usedForeground,
            brake: coopBrake
        )
        for (k, v) in typeRes.extra { inputExtra[k] = v }
        if let hit = typeRes.brakeInterrupt ?? (usedForeground ? coopBrake?.currentInterrupt() : nil) {
            coopBrake?.stop()
            var cr = false
            var fr = false
            if let ctx = coopCtx {
                (cr, fr) = ctx.restore(skipCursorWarp: hit.isMouseReclaim)
            }
            var intRes = hit.asErrorDict(
                completedStepIndex: typeRes.completed,
                totalSteps: typeSteps.count,
                broughtForeground: broughtFg,
                cursorRestored: cr,
                focusRestored: fr,
                waitedIdleMs: waitedIdleMs
            )
            intRes["pressedEnter"] = false
            return intRes
        }
        if !typeRes.ok {
            let skipWarp = coopBrake?.currentInterrupt()?.isMouseReclaim ?? false
            coopBrake?.stop()
            if let ctx = coopCtx {
                _ = ctx.restore(skipCursorWarp: skipWarp)
            }
            if var err = typeRes.errorObj {
                err["inputOccupied"] = usedForeground
                err["focusStolenByApp"] = broughtFg
                err["pressedEnter"] = false
                return err
            }
            return [
                "ok": false,
                "errorCode": "type_text_failed",
                "inputOccupied": usedForeground,
                "focusStolenByApp": broughtFg,
                "pressedEnter": false,
                "error": "文本输入失败，已中止回车。",
            ]
        }

        // Verify typed text via non-destructive AX readback before pressing Enter (or when verify_before_enter requested).
        if !textToType.isEmpty && verifyBeforeEnter {
            usleep(80_000)
            let rb = readInputTextNonDestructive(
                pid: pid,
                windowNumber: windowNumber,
                elementId: "",
                snapshotVersion: ""
            )
            if let errCode = rb.errorCode {
                let skipWarp = coopBrake?.currentInterrupt()?.isMouseReclaim ?? false
                coopBrake?.stop()
                if let ctx = coopCtx {
                    _ = ctx.restore(skipCursorWarp: skipWarp)
                }
                return [
                    "ok": false,
                    "errorCode": errCode,
                    "inputVerified": false,
                    "expectedText": textToType,
                    "readbackMethod": rb.method ?? "ax_value",
                    "pressedEnter": false,
                    "typedText": textToType,
                    "inputOccupied": usedForeground,
                    "focusStolenByApp": broughtFg,
                    "error": rb.error ?? "输入框受保护或无法核对，已拦截回车。",
                ]
            }
            if let actualTxt = rb.text {
                let actNorm = normalizeLineEndings(actualTxt)
                let expNorm = normalizeLineEndings(textToType)
                let methodName = rb.method ?? "ax_value"
                if actNorm != expNorm {
                    let skipWarp = coopBrake?.currentInterrupt()?.isMouseReclaim ?? false
                    coopBrake?.stop()
                    if let ctx = coopCtx {
                        _ = ctx.restore(skipCursorWarp: skipWarp)
                    }
                    return [
                        "ok": false,
                        "status": "input_verification_failed",
                        "errorCode": "input_verification_failed",
                        "inputVerified": false,
                        "actualText": actualTxt,
                        "expectedText": textToType,
                        "readbackMethod": methodName,
                        "verificationReason": "text_mismatch",
                        "pressedEnter": false,
                        "typedText": textToType,
                        "inputOccupied": usedForeground,
                        "focusStolenByApp": broughtFg,
                        "title": row.title,
                        "windowBounds": windowBoundsDict(row.bounds),
                        "error": "回车前 AX 读回核对不一致（期望「\(String(textToType.prefix(60)))」，实际「\(String(actualTxt.prefix(60)))」），已拦截回车避免误发。",
                    ]
                }
                inputExtra["inputVerified"] = true
                inputExtra["actualText"] = actualTxt
                inputExtra["expectedText"] = textToType
                inputExtra["readbackMethod"] = methodName
            } else if pressEnter && verifyVisual {
                // Non-AX canvas fallback: confirm typing produced a visual change before sending Enter.
                let (afterTypeImg, _, _, _) = captureWindowCGImage(
                    windowNumber: windowNumber,
                    maxWidth: 0,
                    timeoutSeconds: 3.0,
                    minCapturedAt: typeAt,
                    windowBounds: row.bounds
                )
                let baseBeforeType = afterClickImg ?? fullImg
                if !imagesVisuallyDifferentDebounced(
                    windowNumber: windowNumber,
                    baseline: baseBeforeType,
                    initialAfter: afterTypeImg,
                    windowBounds: row.bounds,
                    settleMs: 60
                ) {
                    let skipWarp = coopBrake?.currentInterrupt()?.isMouseReclaim ?? false
                    coopBrake?.stop()
                    if let ctx = coopCtx {
                        _ = ctx.restore(skipCursorWarp: skipWarp)
                    }
                    return [
                        "ok": false,
                        "status": "input_verification_failed",
                        "errorCode": "input_verification_failed",
                        "inputVerified": false,
                        "actualText": NSNull(),
                        "expectedText": textToType,
                        "readbackMethod": "visual_fallback",
                        "verificationReason": "no_visual_or_ax_confirmation",
                        "pressedEnter": false,
                        "typedText": textToType,
                        "inputOccupied": usedForeground,
                        "focusStolenByApp": broughtFg,
                        "title": row.title,
                        "windowBounds": windowBoundsDict(row.bounds),
                        "error": "未能通过 AX 读回确认输入内容且键入后画面无变化，已拦截回车避免误发。",
                    ]
                }
                inputExtra["readbackMethod"] = "visual_fallback"
            }
        }

        if pressEnter {
            if usedForeground, let hit = coopBrake?.checkNow() {
                coopBrake?.stop()
                var cr = false
                var fr = false
                if let ctx = coopCtx {
                    (cr, fr) = ctx.restore(skipCursorWarp: hit.isMouseReclaim)
                }
                var intRes = hit.asErrorDict(
                    broughtForeground: broughtFg,
                    cursorRestored: cr,
                    focusRestored: fr,
                    waitedIdleMs: waitedIdleMs
                )
                intRes["pressedEnter"] = false
                return intRes
            }
            if isSecureInputActive() {
                let skipWarp = coopBrake?.currentInterrupt()?.isMouseReclaim ?? false
                coopBrake?.stop()
                if let ctx = coopCtx {
                    _ = ctx.restore(skipCursorWarp: skipWarp)
                }
                return secureInputErrorResponse()
            }
            sendKeyPress(pid: pid, keyCode: 36, flags: [], foreground: usedForeground, brake: coopBrake)
            didPressEnter = true
        }
    }

    let finalBrakeHit = usedForeground ? coopBrake?.currentInterrupt() : nil
    coopBrake?.stop()
    if let ctx = coopCtx {
        if finalBrakeHit == nil {
            usleep(100_000)
        }
        let skipWarp = finalBrakeHit?.isMouseReclaim ?? false
        (cursorRestored, focusRestored) = ctx.restore(skipCursorWarp: skipWarp)
    }
    if let hit = finalBrakeHit {
        var intRes = hit.asErrorDict(
            broughtForeground: broughtFg,
            cursorRestored: cursorRestored,
            focusRestored: focusRestored,
            waitedIdleMs: waitedIdleMs
        )
        intRes["pressedEnter"] = didPressEnter
        return intRes
    }

    var res: [String: Any] = [
        "ok": true,
        "status": hasTextInput ? "clicked_and_typed_live_text" : "clicked_live_text",
        "deliveryMode": usedForeground ? "cooperative_foreground" : "background_pid",
        "captureEngine": capEngine,
        "locator": locatorMode,
        "ocrLineCount": ocrLines.count,
        "liveVerified": true,
        "screenChanged": screenChanged,
        "inputOccupied": usedForeground,
        "focusStolenByApp": broughtFg,
        "broughtToForeground": broughtFg,
        "windowState": row.state,
        "overlayVisibility": overlayVisibilityForState(row.state),
        "matchedText": (chosen["matchedText"] as? String) ?? query,
        "lineText": (chosen["text"] as? String) ?? "",
        "relativeBounds": relBounds,
        "relativeCenter": relCenter,
        "elementBounds": absBounds,
        "pointerXY": absPtr,
        "title": row.title,
        "windowBounds": windowBoundsDict(row.bounds),
        "ocrElapsedMs": ocrMs,
    ]
    for (k, v) in inputExtra { res[k] = v }
    if cursorRestored { res["cursorRestored"] = true }
    if focusRestored { res["focusRestored"] = true }
    if waitedIdleMs > 0 { res["waitedIdleMs"] = waitedIdleMs }
    if !textToType.isEmpty { res["typedText"] = textToType }
    if didPressEnter { res["pressedEnter"] = true }
    if selectAll { res["selectedAll"] = true }
    return res
}

func handleActScrollRead(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = paramInt(params, "pid"), let winNum = paramInt(params, "windowNumber") else {
        return ["ok": false, "errorCode": "invalid_target", "inputOccupied": false, "focusStolenByApp": false, "error": "缺少目标窗口标识"]
    }
    let perms = permissionStatus()
    if !((perms["screenRecording"] as? Bool) ?? false) {
        return [
            "ok": false,
            "errorCode": "screen_recording_permission_required",
            "permissionRequired": "screen_recording",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "permissions": perms,
            "error": "尚未授予 Modot「屏幕录制」权限，无法执行滚动阅读；请在「系统设置 → 隐私与安全性 → 屏幕录制」勾选 Modot。",
        ]
    }
    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
        return ["ok": false, "errorCode": "window_closed", "inputOccupied": false, "focusStolenByApp": false, "error": "目标窗口已关闭"]
    }
    if let stale = validateCoordinateSnapshot(params, row: row) { return stale }

    let direction = ((params["direction"] as? String) ?? "down").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let pages = max(1, min(10, paramInt(params, "pages") ?? 3))
    let regionBounds = paramIntArray(params, "region_bounds")
    let settleMs = max(80, min(1500, paramInt(params, "settle_ms") ?? 260))
    let wheelDelta = paramInt(params, "wheel_delta") ?? ((direction == "up") ? 360 : -360)

    let scrollRelX: Int
    let scrollRelY: Int
    if let reg = regionBounds, reg.count == 4 {
        scrollRelX = reg[0] + reg[2] / 2
        scrollRelY = reg[1] + reg[3] / 2
    } else {
        scrollRelX = row.bounds[2] / 2
        scrollRelY = row.bounds[3] / 2
    }
    let scrollPt = CGPoint(x: Double(row.bounds[0] + scrollRelX), y: Double(row.bounds[1] + scrollRelY))

    var mergedTexts: [String] = []
    var mergedLines: [[String: Any]] = []
    var prevPageTexts: [String] = []
    var pagesRead = 0
    var reachedBoundary = false

    for pageIdx in 0..<pages {
        let (fullImgOpt, capErr, _, _) = captureWindowCGImage(
            windowNumber: windowNumber,
            maxWidth: 0,
            timeoutSeconds: 4.0,
            windowBounds: row.bounds
        )
        guard let fullImg = fullImgOpt else {
            if pagesRead == 0 {
                return ["ok": false, "errorCode": capErr ?? "capture_failed", "inputOccupied": false, "focusStolenByApp": false, "error": "无法抓取窗口画面：\(capErr ?? "unknown")"]
            }
            break
        }
        var targetImg = fullImg
        var ox = 0.0
        var oy = 0.0
        var rw = Double(row.bounds[2])
        var rh = Double(row.bounds[3])
        if let reg = regionBounds, reg.count == 4 {
            let nr = normalizeRegionBounds(reg, winBounds: row.bounds)
            if let cropped = cropImage(fullImg, winBounds: row.bounds, crop: nr) {
                targetImg = cropped
                ox = Double(nr[0])
                oy = Double(nr[1])
                rw = Double(nr[2])
                rh = Double(nr[3])
            }
        }
        let (lines, _, _, _) = runVisionOCR(targetImg, originX: ox, originY: oy, refW: rw, refH: rh)
        let texts = lines.compactMap { $0["text"] as? String }
        pagesRead += 1

        if pageIdx == 0 {
            mergedTexts = texts
            mergedLines = lines
        } else if texts == prevPageTexts {
            reachedBoundary = true
            break
        } else if direction == "up" {
            // Scrolling up into older history: find longest suffix of `texts` matching prefix of `mergedTexts`.
            var overlap = 0
            let maxCheck = min(12, min(texts.count, mergedTexts.count))
            if maxCheck > 0 {
                for k in stride(from: maxCheck, through: 1, by: -1) {
                    if Array(texts.suffix(k)) == Array(mergedTexts.prefix(k)) {
                        overlap = k
                        break
                    }
                }
            }
            let newCount = max(0, texts.count - overlap)
            if newCount > 0 {
                mergedTexts = Array(texts.prefix(newCount)) + mergedTexts
                mergedLines = Array(lines.prefix(newCount)) + mergedLines
            }
        } else {
            // Scrolling down: find longest suffix of `mergedTexts` matching prefix of `texts`.
            var overlap = 0
            let maxCheck = min(12, min(texts.count, mergedTexts.count))
            if maxCheck > 0 {
                for k in stride(from: maxCheck, through: 1, by: -1) {
                    if Array(mergedTexts.suffix(k)) == Array(texts.prefix(k)) {
                        overlap = k
                        break
                    }
                }
            }
            if overlap < texts.count {
                mergedTexts.append(contentsOf: texts[overlap...])
                mergedLines.append(contentsOf: lines[overlap...])
            }
        }
        prevPageTexts = texts

        if pageIdx + 1 < pages {
            sendScrollWheel(pid: pid, pt: scrollPt, delta: wheelDelta, foreground: false, windowNumber: windowNumber)
            usleep(useconds_t(settleMs * 1000))
        }
    }

    return [
        "ok": true,
        "status": "scroll_read_completed",
        "deliveryMode": "background_pid",
        "direction": direction,
        "pagesRead": pagesRead,
        "reachedBoundary": reachedBoundary,
        "ocrLineCount": mergedLines.count,
        "ocrLines": mergedLines,
        "ocrText": mergedTexts.joined(separator: "\n"),
        "ocrEngine": "apple_vision",
        "inputOccupied": false,
        "focusStolenByApp": false,
        "windowState": row.state,
        "overlayVisibility": overlayVisibilityForState(row.state),
        "title": row.title,
        "pointerXY": [Int(scrollPt.x.rounded()), Int(scrollPt.y.rounded())],
        "windowBounds": windowBoundsDict(row.bounds),
    ]
}

func resolveAXWindowForManage(pid: pid_t, row: WindowInfoRow?, preferMinimized: Bool = false) -> AXUIElement? {
    if let r = row, let found = resolveAXWindow(pid: pid, row: r) {
        return found
    }
    let appEl = AXUIElementCreateApplication(pid)
    let windows = (axCopyAttr(appEl, kAXWindowsAttribute as String) as? [AXUIElement]) ?? [AXUIElement]()
    if preferMinimized {
        if let minimizedWin = windows.first(where: { axBool($0, kAXMinimizedAttribute as String, defaultVal: false) }) {
            return minimizedWin
        }
    }
    return windows.first
}

func setAXWindowPosition(_ winEl: AXUIElement, x: Double, y: Double) -> AXError {
    var pt = CGPoint(x: x, y: y)
    guard let axVal = AXValueCreate(.cgPoint, &pt) else { return .failure }
    return AXUIElementSetAttributeValue(winEl, kAXPositionAttribute as CFString, axVal)
}

func setAXWindowSize(_ winEl: AXUIElement, width: Double, height: Double) -> AXError {
    var sz = CGSize(width: width, height: height)
    guard let axVal = AXValueCreate(.cgSize, &sz) else { return .failure }
    return AXUIElementSetAttributeValue(winEl, kAXSizeAttribute as CFString, axVal)
}

func pressAXWindowButton(_ winEl: AXUIElement, attr: String) -> AXError {
    guard let btnVal = axCopyAttr(winEl, attr),
          CFGetTypeID(btnVal) == AXUIElementGetTypeID() else {
        return .attributeUnsupported
    }
    let btnEl = (btnVal as! AXUIElement)
    return AXUIElementPerformAction(btnEl, kAXPressAction as CFString)
}

func visibleScreenBoundsTopLeft(forBounds b: [Int]) -> [Int] {
    return runOnMainSync {
        let ph = primaryDisplayHeight()
        let cx = CGFloat(b[0]) + CGFloat(b[2]) / 2.0
        let cyAppKit = ph - (CGFloat(b[1]) + CGFloat(b[3]) / 2.0)
        let centerPt = NSPoint(x: cx, y: cyAppKit)
        let matched = NSScreen.screens.first(where: { $0.frame.contains(centerPt) }) ?? NSScreen.main ?? NSScreen.screens.first
        if let vis = matched?.visibleFrame {
            return appKitRectToTopLeft(vis)
        }
        return [0, 25, 1440, 875]
    }
}

func handleManageWindow(_ params: [String: Any]) -> [String: Any] {
    guard let pidVal = paramInt(params, "pid"), pidVal > 0,
          let winNum = paramInt(params, "windowNumber"), winNum > 0 else {
        return ["ok": false, "errorCode": "invalid_target", "inputOccupied": false, "focusStolenByApp": false, "error": "缺少目标窗口标识"]
    }
    let rawAction = ((params["action"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let actionMap: [String: String] = [
        "move": "move",
        "move_window": "move",
        "resize": "resize",
        "resize_window": "resize",
        "maximize": "maximize",
        "maximize_window": "maximize",
        "minimize": "minimize",
        "minimize_window": "minimize",
        "restore": "restore",
        "restore_window": "restore",
        "close": "close",
        "close_window": "close",
    ]
    guard let action = actionMap[rawAction] else {
        return ["ok": false, "errorCode": "invalid_action", "inputOccupied": false, "focusStolenByApp": false, "error": "不支持的窗口管理动作：\(rawAction)"]
    }
    guard AXIsProcessTrusted() else {
        return [
            "ok": false,
            "errorCode": "accessibility_permission_required",
            "permissionRequired": "accessibility",
            "action": action,
            "inputOccupied": false,
            "focusStolenByApp": false,
            "permissions": permissionStatus(),
            "error": "尚未授予 Modot「辅助功能」权限，无法管理 macOS 窗口；请在「系统设置 → 隐私与安全性 → 辅助功能」勾选 Modot。",
        ]
    }

    let pid = pid_t(pidVal)
    let windowNumber = UInt32(winNum)
    let row = findWindowRow(pid: pid, windowNumber: windowNumber)
    guard let winEl = resolveAXWindowForManage(pid: pid, row: row, preferMinimized: action == "restore") else {
        return [
            "ok": false,
            "errorCode": "window_closed",
            "action": action,
            "inputOccupied": false,
            "focusStolenByApp": false,
            "error": "目标窗口已关闭或未暴露 Accessibility 窗口句柄",
        ]
    }

    let initialBounds = axFrame(winEl) ?? row?.bounds ?? [0, 0, 0, 0]
    let title = row?.title ?? axString(winEl, kAXTitleAttribute as String)
    var axErr: AXError = .success

    switch action {
    case "move":
        guard let xVal = paramDouble(params, "x"), let yVal = paramDouble(params, "y") else {
            return ["ok": false, "errorCode": "invalid_arguments", "action": action, "inputOccupied": false, "focusStolenByApp": false, "error": "move 需要有效的 x 和 y 坐标"]
        }
        axErr = setAXWindowPosition(winEl, x: xVal, y: yVal)
    case "resize":
        guard let wVal = paramDouble(params, "width"), let hVal = paramDouble(params, "height"), wVal > 0, hVal > 0 else {
            return ["ok": false, "errorCode": "invalid_arguments", "action": action, "inputOccupied": false, "focusStolenByApp": false, "error": "resize 需要大于 0 的 width 和 height"]
        }
        if let xVal = paramDouble(params, "x"), let yVal = paramDouble(params, "y") {
            _ = setAXWindowPosition(winEl, x: xVal, y: yVal)
        }
        axErr = setAXWindowSize(winEl, width: wVal, height: hVal)
    case "minimize":
        axErr = AXUIElementSetAttributeValue(winEl, kAXMinimizedAttribute as CFString, kCFBooleanTrue)
        if axErr != .success {
            axErr = pressAXWindowButton(winEl, attr: kAXMinimizeButtonAttribute as String)
        }
    case "maximize":
        if axBool(winEl, kAXMinimizedAttribute as String, defaultVal: false) {
            _ = AXUIElementSetAttributeValue(winEl, kAXMinimizedAttribute as CFString, kCFBooleanFalse)
            usleep(60_000)
        }
        axErr = pressAXWindowButton(winEl, attr: kAXZoomButtonAttribute as String)
        if axErr != .success {
            let screenRect = visibleScreenBoundsTopLeft(forBounds: initialBounds)
            let posErr = setAXWindowPosition(winEl, x: Double(screenRect[0]), y: Double(screenRect[1]))
            let sizeErr = setAXWindowSize(winEl, width: Double(screenRect[2]), height: Double(screenRect[3]))
            axErr = (posErr == .success || sizeErr == .success) ? .success : sizeErr
        }
    case "restore":
        let wasMinimized = axBool(winEl, kAXMinimizedAttribute as String, defaultVal: false)
        if axBool(winEl, kAXFullScreenAttribute, defaultVal: false) {
            _ = AXUIElementSetAttributeValue(winEl, kAXFullScreenAttribute as CFString, kCFBooleanFalse)
            usleep(80_000)
        }
        let unminErr = AXUIElementSetAttributeValue(winEl, kAXMinimizedAttribute as CFString, kCFBooleanFalse)
        if wasMinimized {
            usleep(80_000)
        }
        let raiseErr = AXUIElementPerformAction(winEl, kAXRaiseAction as CFString)
        if unminErr == .success || raiseErr == .success || (!wasMinimized && unminErr == .attributeUnsupported) {
            axErr = .success
        } else {
            axErr = (unminErr != .success) ? unminErr : raiseErr
        }
    case "close":
        axErr = pressAXWindowButton(winEl, attr: kAXCloseButtonAttribute as String)
        if axErr == .success {
            streamManager.stopWindow(windowNumber)
        }
    default:
        axErr = .actionUnsupported
    }

    if axErr != .success {
        return [
            "ok": false,
            "errorCode": "window_manage_failed",
            "action": action,
            "axError": Int(axErr.rawValue),
            "targetId": "mac:\(pid):\(windowNumber)",
            "inputOccupied": false,
            "focusStolenByApp": false,
            "error": "执行窗口管理动作 \(action) 失败（AXError \(axErr.rawValue)）",
        ]
    }

    if action != "close" {
        usleep(50_000)
    }
    let updatedBounds: [Int]
    if action == "close" {
        updatedBounds = initialBounds
    } else {
        updatedBounds = axFrame(winEl) ?? findWindowRow(pid: pid, windowNumber: windowNumber)?.bounds ?? initialBounds
    }
    let rectDict: [String: Any] = [
        "x": updatedBounds[0],
        "y": updatedBounds[1],
        "width": updatedBounds[2],
        "height": updatedBounds[3],
    ]
    return [
        "ok": true,
        "action": action,
        "targetId": "mac:\(pid):\(windowNumber)",
        "executionBackend": "mac_host_desktop",
        "isolatedInput": false,
        "inputOccupied": false,
        "focusStolenByApp": false,
        "rect": rectDict,
        "windowBounds": windowBoundsDict(updatedBounds),
        "title": title,
    ]
}

func handleFocus(_ params: [String: Any]) -> [String: Any] {
    if paramBool(params, "clear", defaultVal: false) {
        return ["ok": true, "cleared": true]
    }
    if paramBool(params, "raise", defaultVal: false),
       let pidVal = paramInt(params, "pid"),
       let winNum = paramInt(params, "windowNumber"),
       let row = findWindowRow(pid: pid_t(pidVal), windowNumber: UInt32(winNum)) {
        if paramBool(params, "respect_user_idle", defaultVal: false) {
            let mouseIdleMs = paramInt(params, "mouse_idle_ms") ?? paramInt(params, "idle_wait_ms") ?? 450
            let keyIdleMs = paramInt(params, "key_idle_ms") ?? paramInt(params, "typing_idle_ms") ?? 950
            let maxWaitMs = paramInt(params, "max_wait_ms") ?? 6000
            let idleRes = MacCooperativeBrake.waitForUserIdle(mouseIdleMs: mouseIdleMs, keyIdleMs: keyIdleMs, maxWaitMs: maxWaitMs)
            if !idleRes.idle {
                return idleWaitErrorResponse(idleRes)
            }
        }
        let pid = pid_t(pidVal)
        let activated = NSRunningApplication(processIdentifier: pid)?.activate(options: []) ?? false
        if let winEl = resolveAXWindow(pid: pid, row: row) {
            _ = AXUIElementPerformAction(winEl, kAXRaiseAction as CFString)
        }
        return ["ok": true, "raised": activated, "focusStolenByApp": activated]
    }
    return ["ok": true, "skipped": true]
}

func handleConfigureNonActivatingPanel(_ params: [String: Any]) -> [String: Any] {
    let targetWinNum = paramInt(params, "windowNumber") ?? 0
    let targetViewPtr: UInt64? = (params["viewPtr"] as? String).flatMap { UInt64($0) }
    let applyBlock: () -> [String: Any] = {
        let windows = NSApplication.shared.windows
        var matched: NSWindow? = nil
        if let wantPtr = targetViewPtr, wantPtr > 0 {
            for w in windows {
                if let cv = w.contentView {
                    let addr = UInt64(UInt(bitPattern: Unmanaged.passUnretained(cv).toOpaque()))
                    if addr == wantPtr {
                        matched = w
                        break
                    }
                }
            }
        }
        if matched == nil && targetWinNum > 0 {
            matched = windows.first(where: { $0.windowNumber == targetWinNum })
        }
        guard let win = matched else {
            return ["ok": false, "errorCode": "window_not_found", "error": "未找到对应的 Electron 监控窗口"]
        }
        win.hidesOnDeactivate = false
        win.level = .floating
        win.collectionBehavior.insert([.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle])
        let isPanel = (win is NSPanel)
        var becomesKeyOnlyIfNeeded = false
        if let panel = win as? NSPanel {
            if !panel.styleMask.contains(.nonactivatingPanel) {
                panel.styleMask.insert(.nonactivatingPanel)
            }
            panel.isFloatingPanel = true
            panel.hidesOnDeactivate = false
            panel.becomesKeyOnlyIfNeeded = true
            panel.worksWhenModal = true
            becomesKeyOnlyIfNeeded = panel.becomesKeyOnlyIfNeeded
        }
        return [
            "ok": true,
            "windowNumber": win.windowNumber,
            "isPanel": isPanel,
            "hasNonActivatingMask": win.styleMask.contains(.nonactivatingPanel),
            "hidesOnDeactivate": win.hidesOnDeactivate,
            "becomesKeyOnlyIfNeeded": becomesKeyOnlyIfNeeded,
            "canBecomeKey": win.canBecomeKey,
            "canBecomeMain": win.canBecomeMain,
            "level": win.level.rawValue,
        ]
    }
    if Thread.isMainThread {
        return applyBlock()
    }
    return DispatchQueue.main.sync(execute: applyBlock)
}

// MARK: - Native Non-Activating AppKit NSPanel Floating Monitor

func runOnMainSync<T>(_ work: () -> T) -> T {
    if Thread.isMainThread {
        return work()
    }
    return DispatchQueue.main.sync(execute: work)
}

func primaryDisplayHeight() -> CGFloat {
    return NSScreen.screens.first?.frame.height ?? 900.0
}

func topLeftRectToAppKit(_ b: [Int]) -> NSRect {
    let ph = primaryDisplayHeight()
    let x = CGFloat(b[0])
    let y = CGFloat(b[1])
    let w = CGFloat(max(40, b[2]))
    let h = CGFloat(max(28, b[3]))
    return NSRect(x: x, y: ph - y - h, width: w, height: h)
}

func appKitRectToTopLeft(_ r: NSRect) -> [Int] {
    let ph = primaryDisplayHeight()
    return [
        Int(r.origin.x.rounded()),
        Int((ph - r.origin.y - r.size.height).rounded()),
        Int(r.size.width.rounded()),
        Int(r.size.height.rounded()),
    ]
}

final class ModotNonActivatingPanel: NSPanel {
    override var canBecomeKey: Bool { return false }
    override var canBecomeMain: Bool { return false }
}

final class MonitorIconButtonView: NSView {
    enum Kind {
        case fold
        case close
    }

    let kind: Kind
    var isFolded: Bool = false {
        didSet { needsDisplay = true }
    }
    var onClick: (() -> Void)? = nil
    private var hovered: Bool = false {
        didSet { needsDisplay = true }
    }
    private var pressed: Bool = false {
        didSet { needsDisplay = true }
    }
    private var tracking: NSTrackingArea? = nil

    init(frame: NSRect, kind: Kind) {
        self.kind = kind
        super.init(frame: frame)
        wantsLayer = true
    }

    required init?(coder: NSCoder) {
        return nil
    }

    override var isFlipped: Bool { return true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { return true }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let t = tracking { removeTrackingArea(t) }
        let area = NSTrackingArea(
            rect: bounds,
            options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        tracking = area
    }

    override func mouseEntered(with event: NSEvent) { hovered = true }
    override func mouseExited(with event: NSEvent) {
        hovered = false
        pressed = false
    }

    override func mouseDown(with event: NSEvent) {
        pressed = true
    }

    override func mouseUp(with event: NSEvent) {
        let wasPressed = pressed
        pressed = false
        let pt = convert(event.locationInWindow, from: nil)
        if wasPressed && bounds.contains(pt) {
            onClick?()
        }
    }

    override func draw(_ dirtyRect: NSRect) {
        if hovered || pressed {
            let bgColor: NSColor
            if kind == .close {
                bgColor = NSColor(srgbRed: 0.725, green: 0.212, blue: 0.188, alpha: pressed ? 0.95 : 0.85)
            } else {
                bgColor = NSColor(srgbRed: 0.216, green: 0.200, blue: 0.188, alpha: pressed ? 1.0 : 0.85)
            }
            bgColor.setFill()
            NSBezierPath(roundedRect: bounds, xRadius: 6, yRadius: 6).fill()
        }

        let strokeColor = (hovered || pressed)
            ? NSColor.white
            : NSColor(srgbRed: 0.827, green: 0.808, blue: 0.784, alpha: 1.0)
        strokeColor.setStroke()

        let path = NSBezierPath()
        path.lineWidth = 1.6
        path.lineCapStyle = .round
        path.lineJoinStyle = .round

        let cx = bounds.midX
        let cy = bounds.midY
        switch kind {
        case .fold:
            if isFolded {
                // Downward chevron (expand)
                path.move(to: NSPoint(x: cx - 5, y: cy - 2.5))
                path.line(to: NSPoint(x: cx, y: cy + 2.5))
                path.line(to: NSPoint(x: cx + 5, y: cy - 2.5))
            } else {
                // Upward chevron (collapse)
                path.move(to: NSPoint(x: cx - 5, y: cy + 2.5))
                path.line(to: NSPoint(x: cx, y: cy - 2.5))
                path.line(to: NSPoint(x: cx + 5, y: cy + 2.5))
            }
        case .close:
            path.move(to: NSPoint(x: cx - 4.5, y: cy - 4.5))
            path.line(to: NSPoint(x: cx + 4.5, y: cy + 4.5))
            path.move(to: NSPoint(x: cx + 4.5, y: cy - 4.5))
            path.line(to: NSPoint(x: cx - 4.5, y: cy + 4.5))
        }
        path.stroke()
    }
}

final class MonitorBrandBadgeView: NSView {
    override var isFlipped: Bool { return true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { return true }

    override func draw(_ dirtyRect: NSRect) {
        NSColor(srgbRed: 1.0, green: 0.478, blue: 0.102, alpha: 1.0).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: 6, yRadius: 6).fill()
        let ringRect = NSRect(x: bounds.midX - 6.5, y: bounds.midY - 6.5, width: 13, height: 13)
        NSColor(srgbRed: 0.063, green: 0.059, blue: 0.055, alpha: 1.0).setFill()
        NSBezierPath(ovalIn: ringRect).fill()
        let dotRect = NSRect(x: bounds.midX - 3.0, y: bounds.midY - 3.0, width: 6, height: 6)
        NSColor.white.setFill()
        NSBezierPath(ovalIn: dotRect).fill()
    }
}

final class MonitorHeaderDragView: NSView {
    var onDragged: ((NSRect) -> Void)? = nil
    private var dragging: Bool = false
    private var dragStartMouse: NSPoint = .zero
    private var dragStartOrigin: NSPoint = .zero

    override var isFlipped: Bool { return true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { return true }

    override func mouseDown(with event: NSEvent) {
        dragStartMouse = NSEvent.mouseLocation
        dragStartOrigin = window?.frame.origin ?? .zero
        dragging = true
    }

    override func mouseDragged(with event: NSEvent) {
        guard dragging, let win = window else { return }
        let cur = NSEvent.mouseLocation
        let nx = dragStartOrigin.x + (cur.x - dragStartMouse.x)
        let ny = dragStartOrigin.y + (cur.y - dragStartMouse.y)
        win.setFrameOrigin(NSPoint(x: nx, y: ny))
        onDragged?(win.frame)
    }

    override func mouseUp(with event: NSEvent) {
        dragging = false
    }
}

final class MonitorStageView: NSView {
    let waitingLabel: NSTextField
    let imageLayer: CALayer
    let focusBoxLayer: CALayer
    let focusDotLayer: CALayer
    private var lastImageSize: CGSize = .zero
    private var lastOverlay: [String: Any]? = nil

    override init(frame: NSRect) {
        waitingLabel = NSTextField(labelWithString: "等待窗口实时画面…")
        imageLayer = CALayer()
        focusBoxLayer = CALayer()
        focusDotLayer = CALayer()
        super.init(frame: frame)
        wantsLayer = true
        layer?.backgroundColor = CGColor(srgbRed: 0.051, green: 0.047, blue: 0.043, alpha: 1.0)
        layer?.masksToBounds = true

        waitingLabel.font = NSFont.systemFont(ofSize: 12.5, weight: .regular)
        waitingLabel.textColor = NSColor(srgbRed: 0.733, green: 0.706, blue: 0.671, alpha: 1.0)
        waitingLabel.alignment = .center
        waitingLabel.lineBreakMode = .byTruncatingTail
        waitingLabel.frame = NSRect(x: 12, y: max(0, (frame.height - 20) / 2), width: max(40, frame.width - 24), height: 20)
        addSubview(waitingLabel)

        imageLayer.contentsGravity = .resizeAspect
        imageLayer.isHidden = true
        layer?.addSublayer(imageLayer)

        focusBoxLayer.borderWidth = 2.0
        focusBoxLayer.borderColor = CGColor(srgbRed: 1.0, green: 0.478, blue: 0.102, alpha: 1.0)
        focusBoxLayer.backgroundColor = CGColor(srgbRed: 1.0, green: 0.478, blue: 0.102, alpha: 0.14)
        focusBoxLayer.cornerRadius = 4.0
        focusBoxLayer.isHidden = true
        layer?.addSublayer(focusBoxLayer)

        focusDotLayer.backgroundColor = CGColor(srgbRed: 1.0, green: 0.478, blue: 0.102, alpha: 1.0)
        focusDotLayer.borderWidth = 2.0
        focusDotLayer.borderColor = CGColor(srgbRed: 1.0, green: 1.0, blue: 1.0, alpha: 1.0)
        focusDotLayer.cornerRadius = 6.0
        focusDotLayer.isHidden = true
        layer?.addSublayer(focusDotLayer)
    }

    required init?(coder: NSCoder) {
        return nil
    }

    override var isFlipped: Bool { return true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { return true }
    override func mouseDown(with event: NSEvent) {}

    private func fittedImageRect() -> CGRect {
        let stageW = bounds.width
        let stageH = bounds.height
        guard stageW > 0 && stageH > 0 && lastImageSize.width > 0 && lastImageSize.height > 0 else {
            return bounds
        }
        let scale = min(stageW / lastImageSize.width, stageH / lastImageSize.height)
        let rw = lastImageSize.width * scale
        let rh = lastImageSize.height * scale
        return CGRect(x: (stageW - rw) / 2.0, y: (stageH - rh) / 2.0, width: rw, height: rh)
    }

    func setWaitingText(_ text: String) {
        waitingLabel.stringValue = text
    }

    func clearImage() {
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        imageLayer.contents = nil
        imageLayer.isHidden = true
        focusBoxLayer.isHidden = true
        focusDotLayer.isHidden = true
        CATransaction.commit()
        lastImageSize = .zero
        waitingLabel.isHidden = false
    }

    func setImage(_ cgImage: CGImage) {
        lastImageSize = CGSize(width: CGFloat(cgImage.width), height: CGFloat(cgImage.height))
        let imgRect = fittedImageRect()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        imageLayer.frame = imgRect
        imageLayer.contents = cgImage
        imageLayer.isHidden = false
        CATransaction.commit()
        waitingLabel.isHidden = true
        applyOverlay(lastOverlay)
    }

    func applyOverlay(_ overlay: [String: Any]?) {
        lastOverlay = overlay
        guard !imageLayer.isHidden, lastImageSize.width > 0, lastImageSize.height > 0 else {
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            focusBoxLayer.isHidden = true
            focusDotLayer.isHidden = true
            CATransaction.commit()
            return
        }
        let imgRect = fittedImageRect()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        if let box = overlay?["box"] as? [String: Any],
           let lp = (box["leftPct"] as? NSNumber)?.doubleValue,
           let tp = (box["topPct"] as? NSNumber)?.doubleValue,
           let wp = (box["widthPct"] as? NSNumber)?.doubleValue,
           let hp = (box["heightPct"] as? NSNumber)?.doubleValue,
           wp > 0 && hp > 0 {
            let bx = imgRect.origin.x + CGFloat(lp / 100.0) * imgRect.width
            let by = imgRect.origin.y + CGFloat(tp / 100.0) * imgRect.height
            let bw = CGFloat(wp / 100.0) * imgRect.width
            let bh = CGFloat(hp / 100.0) * imgRect.height
            focusBoxLayer.frame = CGRect(x: bx, y: by, width: bw, height: bh)
            focusBoxLayer.isHidden = false
        } else {
            focusBoxLayer.isHidden = true
        }
        if let ptr = overlay?["pointer"] as? [String: Any],
           let lp = (ptr["leftPct"] as? NSNumber)?.doubleValue,
           let tp = (ptr["topPct"] as? NSNumber)?.doubleValue {
            let px = imgRect.origin.x + CGFloat(lp / 100.0) * imgRect.width
            let py = imgRect.origin.y + CGFloat(tp / 100.0) * imgRect.height
            focusDotLayer.frame = CGRect(x: px - 6.0, y: py - 6.0, width: 12.0, height: 12.0)
            focusDotLayer.isHidden = false
        } else {
            focusDotLayer.isHidden = true
        }
        CATransaction.commit()
    }
}

final class MonitorRootView: NSView {
    override var isFlipped: Bool { return true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { return true }
    override func mouseDown(with event: NSEvent) {}
}

final class NativeMonitorPanelSlot {
    let panelId: String
    let panelWidth: CGFloat = 392
    let expandedHeight: CGFloat = 268
    let headerHeight: CGFloat = 42
    let footerHeight: CGFloat = 28

    var panel: ModotNonActivatingPanel? = nil
    var headerView: MonitorHeaderDragView? = nil
    var activityLabel: NSTextField? = nil
    var foldButton: MonitorIconButtonView? = nil
    var closeButton: MonitorIconButtonView? = nil
    var stageView: MonitorStageView? = nil
    var footerView: NSView? = nil
    var siteLabel: NSTextField? = nil
    var captionLabel: NSTextField? = nil

    var visible: Bool = false
    var folded: Bool = false
    var hasPicture: Bool = false
    var live: Bool = false
    var runKey: String = ""
    var dismissedRunKey: String = ""
    var userDragged: Bool = false
    var lastFrameTopLeft: [Int]? = nil
    var activeTargetWindowNumber: UInt32 = 0

    init(panelId: String) {
        self.panelId = panelId
    }

    func ensureCreated(initialBounds: [Int]?) {
        if panel != nil { return }
        let startH = Int(folded ? headerHeight : expandedHeight)
        let initRect: NSRect
        if let b = initialBounds, b.count == 4 {
            initRect = topLeftRectToAppKit([b[0], b[1], Int(panelWidth), startH])
        } else if let b = lastFrameTopLeft, b.count == 4 {
            initRect = topLeftRectToAppKit([b[0], b[1], Int(panelWidth), startH])
        } else {
            let area = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
            initRect = NSRect(x: area.maxX - panelWidth - 20, y: area.minY + 20, width: panelWidth, height: CGFloat(startH))
        }

        let p = ModotNonActivatingPanel(
            contentRect: initRect,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.isFloatingPanel = true
        p.hidesOnDeactivate = false
        p.becomesKeyOnlyIfNeeded = true
        p.worksWhenModal = true
        p.isReleasedWhenClosed = false
        p.isOpaque = false
        p.backgroundColor = NSColor.clear
        p.hasShadow = true
        p.level = .floating
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        p.isMovable = false

        let root = MonitorRootView(frame: NSRect(x: 0, y: 0, width: panelWidth, height: CGFloat(startH)))
        root.wantsLayer = true
        root.layer?.backgroundColor = CGColor(srgbRed: 0.098, green: 0.094, blue: 0.090, alpha: 1.0)
        root.layer?.cornerRadius = 10.0
        root.layer?.masksToBounds = true
        root.layer?.borderWidth = 1.0
        root.layer?.borderColor = CGColor(srgbRed: 1.0, green: 1.0, blue: 1.0, alpha: 0.12)

        let hdr = MonitorHeaderDragView(frame: NSRect(x: 0, y: 0, width: panelWidth, height: headerHeight))
        hdr.onDragged = { [weak self] newFrame in
            guard let self = self else { return }
            self.userDragged = true
            self.lastFrameTopLeft = appKitRectToTopLeft(newFrame)
        }

        let badge = MonitorBrandBadgeView(frame: NSRect(x: 12, y: 10.5, width: 21, height: 21))
        hdr.addSubview(badge)

        let actLabel = NSTextField(labelWithString: "正在查看窗口")
        actLabel.font = NSFont.systemFont(ofSize: 13, weight: .semibold)
        actLabel.textColor = NSColor(srgbRed: 0.980, green: 0.973, blue: 0.961, alpha: 1.0)
        actLabel.lineBreakMode = .byTruncatingTail
        actLabel.frame = NSRect(x: 41, y: 12, width: panelWidth - 114, height: 18)
        hdr.addSubview(actLabel)

        let foldBtn = MonitorIconButtonView(frame: NSRect(x: panelWidth - 68, y: 6.5, width: 29, height: 29), kind: .fold)
        foldBtn.isFolded = folded
        foldBtn.onClick = { [weak self] in
            self?.toggleFoldOnMain()
        }
        hdr.addSubview(foldBtn)

        let closeBtn = MonitorIconButtonView(frame: NSRect(x: panelWidth - 35, y: 6.5, width: 29, height: 29), kind: .close)
        closeBtn.onClick = { [weak self] in
            self?.closeByUserOnMain()
        }
        hdr.addSubview(closeBtn)
        root.addSubview(hdr)

        let stageH = expandedHeight - headerHeight - footerHeight
        let stg = MonitorStageView(frame: NSRect(x: 0, y: headerHeight, width: panelWidth, height: stageH))
        stg.isHidden = folded
        root.addSubview(stg)

        let ftr = MonitorRootView(frame: NSRect(x: 0, y: expandedHeight - footerHeight, width: panelWidth, height: footerHeight))
        let dot = MonitorRootView(frame: NSRect(x: 12, y: 11, width: 6, height: 6))
        dot.wantsLayer = true
        dot.layer?.backgroundColor = CGColor(srgbRed: 1.0, green: 0.580, blue: 0.282, alpha: 1.0)
        dot.layer?.cornerRadius = 3.0
        ftr.addSubview(dot)

        let sLabel = NSTextField(labelWithString: "")
        sLabel.font = NSFont.systemFont(ofSize: 12, weight: .regular)
        sLabel.textColor = NSColor(srgbRed: 0.773, green: 0.749, blue: 0.725, alpha: 1.0)
        sLabel.lineBreakMode = .byTruncatingTail
        sLabel.frame = NSRect(x: 24, y: 6, width: 185, height: 16)
        ftr.addSubview(sLabel)

        let cLabel = NSTextField(labelWithString: "桌面窗口监看")
        cLabel.font = NSFont.systemFont(ofSize: 12, weight: .regular)
        cLabel.textColor = NSColor(srgbRed: 0.671, green: 0.651, blue: 0.631, alpha: 1.0)
        cLabel.alignment = .right
        cLabel.lineBreakMode = .byTruncatingTail
        cLabel.frame = NSRect(x: 212, y: 6, width: panelWidth - 224, height: 16)
        ftr.addSubview(cLabel)
        ftr.isHidden = folded
        root.addSubview(ftr)

        p.contentView = root
        panel = p
        headerView = hdr
        activityLabel = actLabel
        foldButton = foldBtn
        closeButton = closeBtn
        stageView = stg
        footerView = ftr
        siteLabel = sLabel
        captionLabel = cLabel
        lastFrameTopLeft = appKitRectToTopLeft(p.frame)
    }

    func toggleFoldOnMain() {
        folded = !folded
        foldButton?.isFolded = folded
        stageView?.isHidden = folded
        footerView?.isHidden = folded
        guard let p = panel else { return }
        let newH = folded ? headerHeight : expandedHeight
        let topY = p.frame.maxY
        let newFrame = NSRect(x: p.frame.origin.x, y: topY - newH, width: panelWidth, height: newH)
        p.setFrame(newFrame, display: true)
        p.contentView?.frame = NSRect(x: 0, y: 0, width: panelWidth, height: newH)
        lastFrameTopLeft = appKitRectToTopLeft(p.frame)
    }

    func closeByUserOnMain() {
        if !runKey.isEmpty {
            dismissedRunKey = runKey
        }
        visible = false
        hasPicture = false
        live = false
        stageView?.clearImage()
        panel?.orderOut(nil)
        if activeTargetWindowNumber > 0 {
            let wid = activeTargetWindowNumber
            activeTargetWindowNumber = 0
            DispatchQueue.global(qos: .utility).async {
                streamManager.stopWindow(wid)
            }
        }
    }

    func panelMetaDict() -> [String: Any]? {
        guard let p = panel else { return nil }
        return [
            "ok": true,
            "windowNumber": p.windowNumber,
            "isPanel": ((p as NSWindow) is NSPanel),
            "hasNonActivatingMask": p.styleMask.contains(.nonactivatingPanel),
            "hidesOnDeactivate": p.hidesOnDeactivate,
            "becomesKeyOnlyIfNeeded": p.becomesKeyOnlyIfNeeded,
            "canBecomeKey": p.canBecomeKey,
            "canBecomeMain": p.canBecomeMain,
            "level": p.level.rawValue,
        ]
    }

    func statusDict() -> [String: Any] {
        let isDismissed = !dismissedRunKey.isEmpty && !runKey.isEmpty && dismissedRunKey == runKey
        var out: [String: Any] = [
            "ok": true,
            "visible": visible && (panel?.isVisible ?? false),
            "folded": folded,
            "hasPicture": hasPicture,
            "live": live,
            "dismissed": isDismissed,
            "dismissedRunKey": dismissedRunKey,
            "runKey": runKey,
        ]
        if let b = lastFrameTopLeft { out["bounds"] = b }
        if let pm = panelMetaDict() { out["panelMeta"] = pm }
        return out
    }
}

final class NativeMonitorPanelManager {
    private var slots: [String: NativeMonitorPanelSlot] = [:]

    private func slot(for panelId: String) -> NativeMonitorPanelSlot {
        let key = panelId.isEmpty ? "desktop" : panelId
        if let existing = slots[key] { return existing }
        let created = NativeMonitorPanelSlot(panelId: key)
        slots[key] = created
        return created
    }

    func handleSync(_ params: [String: Any]) -> [String: Any] {
        let panelId = (params["panelId"] as? String) ?? "desktop"
        let runKey = (params["runKey"] as? String) ?? ""
        let clearDismissed = paramBool(params, "clearDismissed", defaultVal: false)
        let show = paramBool(params, "show", defaultVal: true)
        let resetFrame = paramBool(params, "resetFrame", defaultVal: false)
        let forcePlace = paramBool(params, "forcePlace", defaultVal: false)
        let bounds = paramIntArray(params, "bounds")
        let activity = params["activity"] as? String
        let site = params["site"] as? String
        let caption = params["caption"] as? String
        let waiting = params["waiting"] as? String
        let overlay = params["overlay"] as? [String: Any]
        let hasOverlayKey = params.keys.contains("overlay")
        let winNum = paramInt(params, "targetWindowNumber") ?? 0
        let imageBase64 = params["imageBase64"] as? String
        var decodedImg: CGImage? = nil
        if let b64 = imageBase64, !b64.isEmpty, let imgData = Data(base64Encoded: b64),
           let src = CGImageSourceCreateWithData(imgData as CFData, nil) {
            decodedImg = CGImageSourceCreateImageAtIndex(src, 0, nil)
        }

        return runOnMainSync {
            let s = self.slot(for: panelId)
            if !runKey.isEmpty { s.runKey = runKey }
            if clearDismissed { s.dismissedRunKey = "" }
            if winNum > 0 { s.activeTargetWindowNumber = UInt32(winNum) }

            let isDismissed = !s.dismissedRunKey.isEmpty && !s.runKey.isEmpty && s.dismissedRunKey == s.runKey
            if !show || isDismissed {
                s.visible = false
                s.panel?.orderOut(nil)
                return s.statusDict()
            }

            s.ensureCreated(initialBounds: bounds)
            if let act = activity { s.activityLabel?.stringValue = act }
            if let st = site { s.siteLabel?.stringValue = st }
            if let cap = caption { s.captionLabel?.stringValue = cap }
            if let wt = waiting { s.stageView?.setWaitingText(wt) }

            if resetFrame {
                s.hasPicture = false
                s.live = false
                s.stageView?.clearImage()
            }
            if let img = decodedImg {
                s.stageView?.setImage(img)
                s.hasPicture = true
                s.live = paramBool(params, "live", defaultVal: true)
            }
            if hasOverlayKey {
                s.stageView?.applyOverlay(overlay)
            }

            if let p = s.panel {
                if let b = bounds, b.count == 4, (forcePlace || !s.userDragged) {
                    let h = Int(s.folded ? s.headerHeight : s.expandedHeight)
                    let rect = topLeftRectToAppKit([b[0], b[1], Int(s.panelWidth), h])
                    p.setFrame(rect, display: true)
                    p.contentView?.frame = NSRect(x: 0, y: 0, width: s.panelWidth, height: CGFloat(h))
                    s.lastFrameTopLeft = appKitRectToTopLeft(p.frame)
                }
                if !s.visible || !p.isVisible {
                    p.orderFrontRegardless()
                    s.visible = true
                }
            }
            return s.statusDict()
        }
    }

    func handleSample(_ params: [String: Any]) -> [String: Any] {
        let panelId = (params["panelId"] as? String) ?? "desktop"
        guard let pidVal = paramInt(params, "pid"), let winNum = paramInt(params, "windowNumber") else {
            return ["ok": false, "errorCode": "invalid_target", "error": "缺少目标窗口标识"]
        }
        let pid = pid_t(pidVal)
        let windowNumber = UInt32(winNum)
        let maxWidth = paramInt(params, "max_width") ?? 784
        let overlay = params["overlay"] as? [String: Any]
        let hasOverlayKey = params.keys.contains("overlay")
        let caption = params["caption"] as? String

        // Skip capture if panel is hidden, folded, or dismissed by user.
        let canSample: (Bool, [String: Any]) = runOnMainSync {
            let s = self.slot(for: panelId)
            let isDismissed = !s.dismissedRunKey.isEmpty && !s.runKey.isEmpty && s.dismissedRunKey == s.runKey
            let active = s.visible && !s.folded && !isDismissed && (s.panel?.isVisible ?? false)
            return (active, s.statusDict())
        }
        if !canSample.0 {
            var res = canSample.1
            res["skipped"] = true
            return res
        }

        guard let row = findWindowRow(pid: pid, windowNumber: windowNumber) else {
            streamManager.stopWindow(windowNumber)
            return runOnMainSync {
                let s = self.slot(for: panelId)
                s.hasPicture = false
                s.live = false
                s.stageView?.clearImage()
                var out = s.statusDict()
                out["ok"] = false
                out["errorCode"] = "window_closed"
                return out
            }
        }

        let (cgImg, capErr, capEngine, _) = captureWindowCGImage(
            windowNumber: windowNumber,
            maxWidth: maxWidth,
            timeoutSeconds: 3.0,
            nonBlocking: true,
            allowRecentCache: true,
            windowBounds: row.bounds
        )
        if capErr == "capture_busy" {
            return ["ok": false, "busy": true, "errorCode": "capture_busy"]
        }
        guard let img = cgImg else {
            return [
                "ok": false,
                "errorCode": capErr ?? "capture_failed",
                "windowState": row.state,
                "overlayVisibility": overlayVisibilityForState(row.state),
                "windowBounds": row.bounds,
                "title": row.title,
            ]
        }

        return runOnMainSync {
            let s = self.slot(for: panelId)
            if !s.visible || s.folded {
                var out = s.statusDict()
                out["skipped"] = true
                return out
            }
            s.activeTargetWindowNumber = windowNumber
            s.stageView?.setImage(img)
            if hasOverlayKey {
                s.stageView?.applyOverlay(overlay)
            }
            s.siteLabel?.stringValue = row.title
            if let cap = caption {
                s.captionLabel?.stringValue = cap
            }
            s.hasPicture = true
            s.live = true
            var out = s.statusDict()
            out["captureEngine"] = capEngine
            out["width"] = img.width
            out["height"] = img.height
            out["title"] = row.title
            out["windowState"] = row.state
            out["minimized"] = row.isMinimized
            out["isMinimized"] = row.isMinimized
            out["isFullScreen"] = row.isFullScreen
            out["onOtherSpace"] = row.onOtherSpace
            out["displayBackingScale"] = row.displayBackingScale
            out["overlayVisibility"] = overlayVisibilityForState(row.state)
            out["windowBounds"] = row.bounds
            return out
        }
    }

    func handleHide(_ params: [String: Any]) -> [String: Any] {
        let panelId = (params["panelId"] as? String) ?? "desktop"
        let destroy = paramBool(params, "destroy", defaultVal: false)
        let resetDismissed = paramBool(params, "resetDismissed", defaultVal: false)
        return runOnMainSync {
            let s = self.slot(for: panelId)
            s.visible = false
            s.hasPicture = false
            s.live = false
            s.stageView?.clearImage()
            s.panel?.orderOut(nil)
            if resetDismissed { s.dismissedRunKey = "" }
            if destroy {
                s.panel?.close()
                s.panel = nil
                s.headerView = nil
                s.activityLabel = nil
                s.foldButton = nil
                s.closeButton = nil
                s.stageView = nil
                s.footerView = nil
                s.siteLabel = nil
                s.captionLabel = nil
                s.userDragged = false
            }
            return s.statusDict()
        }
    }

    func handleStatus(_ params: [String: Any]) -> [String: Any] {
        let panelId = (params["panelId"] as? String) ?? "desktop"
        return runOnMainSync {
            return self.slot(for: panelId).statusDict()
        }
    }

    func hideAll() {
        let work = {
            for (_, s) in self.slots {
                s.visible = false
                s.hasPicture = false
                s.live = false
                s.panel?.orderOut(nil)
            }
        }
        if Thread.isMainThread {
            work()
        } else {
            DispatchQueue.main.async(execute: work)
        }
    }
}

let nativeMonitorPanels = NativeMonitorPanelManager()

// MARK: - Dispatch Loop

func dispatchRequest(method: String, params: [String: Any]) -> [String: Any] {
    switch method {
    case "ping":
        return ["ok": true, "platform": "darwin", "hostMode": hostModeName(), "permissions": permissionStatus(probeSck: true)]
    case "permissions":
        return ["ok": true, "permissions": permissionStatus(probeSck: true)]
    case "request_permission":
        return requestPermission(
            kind: (params["kind"] as? String) ?? "accessibility",
            openSettings: paramBool(params, "open_settings", defaultVal: false)
        )
    case "open_permission_settings":
        return openPermissionSettings(kind: (params["kind"] as? String) ?? "accessibility")
    case "list_targets":
        return handleListTargets(params)
    case "get_window_rect":
        return handleGetWindowRect(params)
    case "observe_window":
        return handleObserveWindow(params)
    case "capture_frame":
        return handleCaptureFrame(params)
    case "stop_stream":
        if let winNum = paramInt(params, "windowNumber"), winNum > 0 {
            streamManager.stopWindow(UInt32(winNum))
        } else {
            streamManager.stopAll()
        }
        return ["ok": true]
    case "act_ax":
        return handleActAX(params)
    case "act_input":
        return handleActInput(params)
    case "act_click_text":
        return handleActClickText(params)
    case "act_scroll_read":
        return handleActScrollRead(params)
    case "manage_window":
        return handleManageWindow(params)
    case "focus":
        return handleFocus(params)
    case "configure_nonactivating_panel":
        return handleConfigureNonActivatingPanel(params)
    case "monitor_panel_sync":
        return nativeMonitorPanels.handleSync(params)
    case "monitor_panel_sample":
        return nativeMonitorPanels.handleSample(params)
    case "monitor_panel_hide":
        return nativeMonitorPanels.handleHide(params)
    case "monitor_panel_status":
        return nativeMonitorPanels.handleStatus(params)
    default:
        return ["ok": false, "errorCode": "unsupported_method", "error": "未知的 macOS 桌面助手方法：\(method)"]
    }
}

func queueForRequest(method: String, params: [String: Any]) -> DispatchQueue {
    let targetPid: pid_t? = paramInt(params, "pid").map { pid_t($0) }
    let isGeneral = (
        method == "capture_frame" ||
        method == "get_window_rect" ||
        method == "stop_stream" ||
        method == "list_targets" ||
        method == "permissions" ||
        method == "request_permission" ||
        method == "open_permission_settings" ||
        method == "configure_nonactivating_panel" ||
        method == "monitor_panel_sync" ||
        method == "monitor_panel_sample" ||
        method == "monitor_panel_hide" ||
        method == "monitor_panel_status" ||
        method == "ping"
    )
    return isGeneral ? pidQueues.queue(for: nil) : pidQueues.queue(for: targetPid)
}

#if MODOT_DYLIB
// Exported C ABI for Electron main-process N-API addon (`mac-desktop-native.node`).
// Runs 100% inside Modot.app/Contents/MacOS/Modot PID — zero subprocess TCC -3801!
public typealias ModotMacCallback = @convention(c) (UnsafeMutableRawPointer?, UnsafePointer<CChar>?) -> Void

@_cdecl("modot_mac_desktop_init")
public func modot_mac_desktop_init() {
    DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 2.0) {
        warmVisionOCRAsync()
    }
}

@_cdecl("modot_mac_desktop_call_async")
public func modot_mac_desktop_call_async(
    _ reqPtr: UnsafePointer<CChar>?,
    _ ctx: UnsafeMutableRawPointer?,
    _ cb: ModotMacCallback?
) {
    let rawStr = reqPtr.map { String(cString: $0) } ?? "{}"
    guard let data = rawStr.data(using: .utf8),
          let req = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
        let errJson = "{\"ok\":false,\"errorCode\":\"invalid_json\",\"error\":\"无效的原生请求 JSON\"}"
        errJson.withCString { cptr in cb?(ctx, cptr) }
        return
    }
    let method = (req["method"] as? String) ?? ""
    let params = (req["params"] as? [String: Any]) ?? [:]
    let queue = queueForRequest(method: method, params: params)
    queue.async {
        autoreleasepool {
            let res = dispatchRequest(method: method, params: params)
            let outJson: String
            if let outData = try? JSONSerialization.data(withJSONObject: res, options: []),
               let text = String(data: outData, encoding: .utf8) {
                outJson = text
            } else {
                outJson = "{\"ok\":false,\"errorCode\":\"serialize_failed\",\"error\":\"原生响应序列化失败\"}"
            }
            outJson.withCString { cptr in cb?(ctx, cptr) }
        }
    }
}

@_cdecl("modot_mac_desktop_shutdown")
public func modot_mac_desktop_shutdown() {
    nativeMonitorPanels.hideAll()
    streamManager.stopAll()
}
#else
func runStdinLoop() {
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
                streamManager.stopAll()
                writer.send(["id": reqId, "result": ["ok": true]])
                return
            }
            let queue = queueForRequest(method: method, params: params)
            queue.async {
                autoreleasepool {
                    let res = dispatchRequest(method: method, params: params)
                    writer.send(["id": reqId, "result": res])
                }
            }
        }
    }
}

func runServer() {
    // Initialize a prohibited (non-Dock, headless) NSApplication so macOS pumps CFRunLoop + AppKit XPC
    // sources required by ScreenCaptureKit / replayd and live NSWorkspace frontmostApplication updates.
    let app = NSApplication.shared
    _ = app.setActivationPolicy(.prohibited)
    DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 2.0) {
        warmVisionOCRAsync()
    }
    let readerQueue = DispatchQueue(label: "org.modot.macdesktop.stdin")
    readerQueue.async {
        runStdinLoop()
        streamManager.stopAll()
        DispatchQueue.main.async {
            NSApplication.shared.terminate(nil)
        }
        usleep(100_000)
        exit(0)
    }
    app.run()
}

func runMacDesktopCLI() {
    if CommandLine.arguments.contains("--permissions") {
        let out = ["ok": true, "permissions": permissionStatus(probeSck: true)] as [String: Any]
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
    } else if let idx = CommandLine.arguments.firstIndex(of: "--capture-window"),
              idx + 3 < CommandLine.arguments.count,
              let winNum = UInt32(CommandLine.arguments[idx + 1]),
              let maxW = Int(CommandLine.arguments[idx + 2]) {
        let outPath = CommandLine.arguments[idx + 3]
        let app = NSApplication.shared
        _ = app.setActivationPolicy(.prohibited)
        DispatchQueue.global(qos: .userInitiated).async {
            let (cgImg, err) = captureWindowViaScreenCaptureKit(windowNumber: winNum, maxWidth: maxW, timeoutSeconds: 4.5)
            if let img = cgImg, let (pngData, _) = encodeImage(img, jpegQuality: nil) {
                do {
                    try pngData.write(to: URL(fileURLWithPath: outPath))
                    exit(0)
                } catch {
                    let msg = "isolated_sck_write_failed: \(error.localizedDescription)\n"
                    FileHandle.standardError.write(msg.data(using: .utf8) ?? Data())
                    exit(2)
                }
            } else {
                let msg = "\(err ?? "isolated_sck_capture_failed")\n"
                FileHandle.standardError.write(msg.data(using: .utf8) ?? Data())
                exit(1)
            }
        }
        app.run()
    } else {
        runServer()
    }
}
#endif
