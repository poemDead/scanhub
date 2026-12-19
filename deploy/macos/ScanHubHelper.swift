import AppKit
import Foundation

// ScanHubHelper:
// 1) Default mode: handles scanhub://reveal?path=... and scanhub://open?path=...
// 2) --sync-daemon mode: silently watches ScanHub SSE (/api/events) and runs icloud-sync.sh on doc changes.

func loadEnvFile(_ path: String) -> [String: String] {
    var env: [String: String] = [:]
    guard let content = try? String(contentsOfFile: path, encoding: .utf8) else { return env }
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    for rawLine in content.components(separatedBy: .newlines) {
        let line = rawLine.trimmingCharacters(in: .whitespaces)
        if line.isEmpty || line.hasPrefix("#") { continue }
        guard let eq = line.firstIndex(of: "=") else { continue }
        let key = String(line[..<eq]).trimmingCharacters(in: .whitespaces)
        var val = String(line[line.index(after: eq)...]).trimmingCharacters(in: .whitespaces)
        if (val.hasPrefix("\"") && val.hasSuffix("\"")) || (val.hasPrefix("'") && val.hasSuffix("'")) {
            val = String(val.dropFirst().dropLast())
        }
        val = val.replacingOccurrences(of: "$HOME", with: home)
        if val.hasPrefix("~/") {
            val = home + String(val.dropFirst())
        }
        env[key] = val
    }
    return env
}

func configEnv() -> [String: String] {
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    return loadEnvFile("\(home)/.config/scanhub/icloud.env")
}

func syncScriptPath() -> String {
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    if let custom = configEnv()["SYNC_SCRIPT"], !custom.isEmpty {
        return custom
    }
    return "\(home)/.local/share/scanhub/deploy/icloud-sync.sh"
}

@discardableResult
func runSyncScript(silent: Bool = true) -> Int32 {
    let script = syncScriptPath()
    guard FileManager.default.isExecutableFile(atPath: script) || FileManager.default.fileExists(atPath: script) else {
        return 127
    }
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/bin/bash")
    proc.arguments = [script]
    var env = ProcessInfo.processInfo.environment
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    if silent {
        env["SCANHUB_SYNC_SILENT"] = "1"
    }
    proc.environment = env
    do {
        try proc.run()
        proc.waitUntilExit()
        return proc.terminationStatus
    } catch {
        return 1
    }
}

func notify(title: String, message: String) {
    let safeTitle = title.replacingOccurrences(of: "\"", with: "\\\"")
    let safeMsg = message.replacingOccurrences(of: "\"", with: "\\\"")
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
    proc.arguments = ["-e", "display notification \"\(safeMsg)\" with title \"\(safeTitle)\""]
    try? proc.run()
}

func isSafeRelativePath(_ rel: String) -> Bool {
    if rel.isEmpty || rel.hasPrefix("/") || rel.hasPrefix("\\") { return false }
    let parts = rel.split(separator: "/")
    for p in parts {
        if p == ".." || p == "." { return false }
    }
    return true
}

func handleScanHubURL(_ url: URL) {
    guard url.scheme?.lowercased() == "scanhub" else { return }
    let action = (url.host ?? "").lowercased()
    guard action == "reveal" || action == "open" else { return }

    let comps = URLComponents(url: url, resolvingAgainstBaseURL: false)
    guard let rel = comps?.queryItems?.first(where: { $0.name == "path" })?.value,
          isSafeRelativePath(rel) else {
        notify(title: "ScanHub", message: "无效的文件路径")
        return
    }

    let env = configEnv()
    guard let dest = env["ICLOUD_DEST"], !dest.isEmpty else {
        notify(title: "ScanHub", message: "未配置 ~/.config/scanhub/icloud.env 的 ICLOUD_DEST")
        return
    }

    let targetURL = URL(fileURLWithPath: dest).appendingPathComponent(rel)
    let fm = FileManager.default

    if !fm.fileExists(atPath: targetURL.path) {
        // 刚扫完的文件可能还在同步队列中，先主动触发一次静默同步
        _ = runSyncScript(silent: true)
    }

    guard fm.fileExists(atPath: targetURL.path) else {
        notify(title: "ScanHub", message: "本地暂未找到该文件，请确认已同步到 iCloud：\(rel)")
        return
    }

    if action == "reveal" {
        NSWorkspace.shared.activateFileViewerSelecting([targetURL])
    } else {
        NSWorkspace.shared.open(targetURL)
    }
}

// MARK: - SSE Sync Daemon

func eventsURLString() -> String? {
    let env = configEnv()
    if let explicit = env["EVENTS_URL"], !explicit.isEmpty {
        return explicit
    }
    guard let api = env["API"], let u = URL(string: api),
          let scheme = u.scheme, let host = u.host else {
        return nil
    }
    let portPart = u.port.map { ":\($0)" } ?? ""
    return "\(scheme)://\(host)\(portPart)/api/events"
}

func logDaemon(_ msg: String) {
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    let logPath = "\(home)/.local/share/scanhub/icloud-daemon.log"
    let df = DateFormatter()
    df.dateFormat = "yyyy-MM-dd HH:mm:ss"
    let line = "[\(df.string(from: Date()))] \(msg)\n"
    if let data = line.data(using: .utf8) {
        if FileManager.default.fileExists(atPath: logPath),
           let fh = try? FileHandle(forWritingTo: URL(fileURLWithPath: logPath)) {
            defer { try? fh.close() }
            _ = try? fh.seekToEnd()
            try? fh.write(contentsOf: data)
        } else {
            try? data.write(to: URL(fileURLWithPath: logPath))
        }
    }
}

func runSyncDaemon() -> Never {
    logDaemon("ScanHub iCloud sync daemon started")
    let syncQueue = DispatchQueue(label: "local.scanhub.sync")
    var pendingWork: DispatchWorkItem?
    let debounceLock = NSLock()

    func scheduleSync(delay: TimeInterval, reason: String) {
        debounceLock.lock()
        pendingWork?.cancel()
        let item = DispatchWorkItem {
            logDaemon("Trigger sync (\(reason))")
            let rc = runSyncScript(silent: true)
            logDaemon("Sync finished rc=\(rc)")
        }
        pendingWork = item
        debounceLock.unlock()
        syncQueue.asyncAfter(deadline: .now() + delay, execute: item)
    }

    // 定期保底同步（每 6 小时）
    let periodic = DispatchSource.makeTimerSource(queue: syncQueue)
    periodic.schedule(deadline: .now() + 21600, repeating: 21600)
    periodic.setEventHandler {
        scheduleSync(delay: 1, reason: "periodic")
    }
    periodic.resume()

    var backoff: TimeInterval = 5

    while true {
        guard let urlStr = eventsURLString() else {
            logDaemon("Missing API/EVENTS_URL in ~/.config/scanhub/icloud.env; retrying in 60s")
            Thread.sleep(forTimeInterval: 60)
            continue
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/curl")
        proc.arguments = ["-sN", "--connect-timeout", "5", "--no-buffer", urlStr]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice

        do {
            try proc.run()
        } catch {
            logDaemon("Failed to launch curl: \(error)")
            Thread.sleep(forTimeInterval: backoff)
            backoff = min(backoff * 2, 60)
            continue
        }

        let handle = pipe.fileHandleForReading
        var buffer = Data()
        var connected = false

        while true {
            let chunk = handle.availableData
            if chunk.isEmpty { break }
            if !connected {
                connected = true
                backoff = 5
                logDaemon("Connected to SSE \(urlStr)")
                scheduleSync(delay: 2, reason: "connected")
            }
            buffer.append(chunk)
            while let nl = buffer.firstIndex(of: 0x0A) {
                let lineData = buffer[..<nl]
                buffer.removeSubrange(...nl)
                guard let line = String(data: lineData, encoding: .utf8) else { continue }
                if line.hasPrefix("data:") {
                    let payload = line.dropFirst(5).trimmingCharacters(in: .whitespaces)
                    if payload.contains("\"type\":\"doc\"") || payload.contains("\"type\": \"doc\"") {
                        scheduleSync(delay: 5, reason: "doc-event")
                    }
                }
            }
        }

        proc.waitUntilExit()
        if connected {
            logDaemon("SSE disconnected (rc=\(proc.terminationStatus)), reconnecting in \(Int(backoff))s")
        }
        Thread.sleep(forTimeInterval: backoff)
        backoff = min(backoff * 2, 60)
    }
}

// MARK: - AppDelegate for URL Scheme mode

final class HelperDelegate: NSObject, NSApplicationDelegate {
    private var handledURL = false

    func application(_ application: NSApplication, open urls: [URL]) {
        handledURL = true
        for u in urls {
            handleScanHubURL(u)
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
            NSApp.terminate(nil)
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        // 如果不是通过 URL Scheme 打开，1 秒后自动退出避免挂着
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) { [weak self] in
            if self?.handledURL == false {
                NSApp.terminate(nil)
            }
        }
    }
}

if CommandLine.arguments.contains("--sync-daemon") {
    runSyncDaemon()
} else {
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let delegate = HelperDelegate()
    app.delegate = delegate
    app.run()
}
