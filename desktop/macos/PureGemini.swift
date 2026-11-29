import AppKit
import Darwin
import Foundation

private enum Action: String {
    case status, doctor, install, repair, pause, resume, update, rollback
    case checkUpdates = "check-updates"
    case connection = "connection-instructions"
    case connectionTest = "connection-test"
    case browserOpen = "browser-open"
    case chromeConnect = "chrome-connect"
    case chromeBetaConnect = "chrome-beta-connect"
    case resumePrompt = "resume-prompt"
    case compactHandoff = "compact-handoff"
    case geminiReconnect = "gemini-reconnect"
    case geminiAutoHealToggle = "gemini-auto-heal-toggle"
    case projectOpen = "project-open"
    case inspectAnyFolder = "inspect-any-folder"
    case openAnyFolder = "open-any-folder"
    case setup = "setup-status"
    case planToggle = "plan-toggle"
    case planLock = "plan-lock"
    case planUnlock = "plan-unlock"
    case snapshotCreate = "snapshot-create"
    case undoTurn = "undo-turn"
    case folderAdopt = "folder-adopt"
    case folderSyncBack = "folder-sync-back"
    case shareFile = "share-file"
    case clearShared = "clear-shared"
    case relayToggle = "relay-toggle"
    case relayAddDir = "relay-add-dir"
    case relayRemoveDir = "relay-remove-dir"
    case secretList = "secret-list"
    case secretSet = "secret-set"
    case secretDelete = "secret-delete"

    var title: String {
        switch self {
        case .status: return "刷新状态"
        case .doctor: return "诊断"
        case .install: return "安装"
        case .repair: return "修复"
        case .pause: return "暂停后台"
        case .resume: return "恢复后台"
        case .checkUpdates: return "检查更新"
        case .update: return "安装更新"
        case .rollback: return "恢复上一版"
        case .connection: return "接入说明"
        case .connectionTest: return "接入自检"
        case .browserOpen: return "打开专用浏览器"
        case .chromeConnect: return "连接日常 Chrome"
        case .chromeBetaConnect: return "连接 Chrome Beta"
        case .resumePrompt: return "复制续接口令"
        case .compactHandoff: return "换新对话继续"
        case .geminiReconnect: return "重启 Gemini 修复卡死"
        case .geminiAutoHealToggle: return "切换 Gemini 自动修复"
        case .projectOpen: return "进入项目…"
        case .inspectAnyFolder: return "检查项目文件夹"
        case .openAnyFolder: return "打开项目文件夹…"
        case .setup: return "新手接入向导…"
        case .planToggle: return "切换只读锁"
        case .planLock: return "锁定项目"
        case .planUnlock: return "解锁项目"
        case .snapshotCreate: return "保存快照"
        case .undoTurn: return "撤销刚才的改动"
        case .folderAdopt: return "纳管普通目录…"
        case .folderSyncBack: return "同步改动回原目录"
        case .shareFile: return "临时共享文件给 Gemini…"
        case .clearShared: return "清空临时共享区"
        case .relayToggle: return "切换白名单只读中转"
        case .relayAddDir: return "添加白名单只读目录…"
        case .relayRemoveDir: return "移除白名单只读目录"
        case .secretList: return "API 密钥保险箱…"
        case .secretSet: return "保存密钥"
        case .secretDelete: return "删除密钥"
        }
    }

    var timeout: TimeInterval {
        switch self {
        case .status: return 8
        case .doctor, .connection, .connectionTest, .resumePrompt, .geminiAutoHealToggle, .setup, .secretList, .secretSet, .secretDelete, .inspectAnyFolder, .relayToggle, .relayAddDir, .relayRemoveDir: return 15
        case .pause, .resume, .planToggle, .planLock, .planUnlock, .snapshotCreate, .geminiReconnect, .clearShared: return 30
        case .checkUpdates, .browserOpen, .compactHandoff: return 45
        case .chromeConnect, .chromeBetaConnect, .projectOpen, .openAnyFolder, .undoTurn, .folderAdopt, .folderSyncBack, .shareFile: return 90
        case .install, .repair, .rollback: return 120
        case .update: return 420
        }
    }
}

private struct Component: Decodable {
    let state: String?
    let message: String?
    let version: String?
}

private struct SessionFatigue: Decodable {
    let turnCount: Int?
    let receiptBytes: Int?
    let recommended: Bool?
    let label: String?

    enum CodingKeys: String, CodingKey {
        case recommended, label
        case turnCount = "turn_count"
        case receiptBytes = "receipt_bytes"
    }
}

private struct GeminiHealth: Decodable {
    let state: String?
    let wedged: Bool?
    let lagging: Bool?
    let rpcCode4Count: Int?
    let autoHealEnabled: Bool?
    let message: String?

    enum CodingKeys: String, CodingKey {
        case state, wedged, lagging, message
        case rpcCode4Count = "rpc_code4_count"
        case autoHealEnabled = "auto_heal_enabled"
    }
}

private struct ManagedProject: Decodable {
    let name: String
    let kind: String
    let workDir: String?
    let originDir: String?
    let planLocked: Bool?
    let daemonExempt: Bool?
    let isArchived: Bool?
    let dirtyCount: Int?
    let timedUnlockRemainingMin: Int?
    let hasSnapshot: Bool?
    let latestSnapshotAt: String?
    let currentStep: String?
    let sessionFatigue: SessionFatigue?

    enum CodingKeys: String, CodingKey {
        case name, kind
        case workDir = "work_dir"
        case originDir = "origin_dir"
        case planLocked = "plan_locked"
        case daemonExempt = "daemon_exempt"
        case isArchived = "is_archived"
        case dirtyCount = "dirty_count"
        case timedUnlockRemainingMin = "timed_unlock_remaining_min"
        case hasSnapshot = "has_snapshot"
        case latestSnapshotAt = "latest_snapshot_at"
        case currentStep = "current_step"
        case sessionFatigue = "session_fatigue"
    }
}

private struct Activity: Decodable {
    let busy: Bool?
    let activeCount: Int?
    let unknown: Bool?

    enum CodingKeys: String, CodingKey {
        case busy, unknown
        case activeCount = "active_count"
    }
}

private struct SharedSummary: Decodable {
    let batchCount: Int?
    let totalBytes: Int?

    enum CodingKeys: String, CodingKey {
        case batchCount = "batch_count"
        case totalBytes = "total_bytes"
    }
}

private struct ReadRelayStatus: Decodable {
    let enabled: Bool?
    let allowDirs: [String]?
    let allowCount: Int?
    let shared: SharedSummary?

    enum CodingKeys: String, CodingKey {
        case enabled, shared
        case allowDirs = "allow_dirs"
        case allowCount = "allow_count"
    }
}

private struct Status: Decodable {
    let version: String?
    let installation: Component?
    let service: Component?
    let gemini: Component?
    let geminiHealth: GeminiHealth?
    let readRelay: ReadRelayStatus?
    let browser: Component?
    let userChrome: Component?
    let userChromeBeta: Component?
    let planMode: Component?
    let projects: [ManagedProject]?
    let activity: Activity?
    let connection: Component?
    let update: Component?

    enum CodingKeys: String, CodingKey {
        case version, installation, service, gemini, browser, projects, activity, connection, update
        case geminiHealth = "gemini_health"
        case readRelay = "read_relay"
        case userChrome = "user_chrome"
        case userChromeBeta = "user_chrome_beta"
        case planMode = "plan_mode"
    }
}

private struct FolderInfo: Decodable {
    let kind: String?
    let name: String?
    let path: String?
    let dirty: Bool?
    let dirtyCount: Int?
    let dirtyFiles: [String]?
    let exists: Bool?

    enum CodingKeys: String, CodingKey {
        case kind, name, path, dirty, exists
        case dirtyCount = "dirty_count"
        case dirtyFiles = "dirty_files"
    }
}

private struct Reply: Decodable {
    let ok: Bool
    let message: String
    let status: Status?
    let update: Component?
    let details: String?
    let setup: SetupSummary?
    let folderInfo: FolderInfo?

    enum CodingKeys: String, CodingKey {
        case ok, message, status, update, details, setup
        case folderInfo = "folder_info"
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        ok = try values.decode(Bool.self, forKey: .ok)
        message = try values.decode(String.self, forKey: .message)
        status = try values.decodeIfPresent(Status.self, forKey: .status)
        update = try values.decodeIfPresent(Component.self, forKey: .update)
        details = try? values.decode(String.self, forKey: .details)
        setup = try values.decodeIfPresent(SetupSummary.self, forKey: .setup)
        folderInfo = try values.decodeIfPresent(FolderInfo.self, forKey: .folderInfo)
    }
}

private struct SetupStep: Decodable {
    let state: String
    let title: String
    let detail: String
    let action: String?
}

private struct SetupSummary: Decodable {
    let schemaVersion: Int
    let stage: String
    let workspacePath: String
    let local: SetupStep
    let gemini: SetupStep
    let connection: SetupStep
    let canProbe: Bool
    let optionalHelp: String

    enum CodingKeys: String, CodingKey {
        case stage, local, gemini, connection
        case schemaVersion = "schema_version", workspacePath = "workspace_path"
        case canProbe = "can_probe", optionalHelp = "optional_help"
    }
}

private enum HelperFailure: String, Error {
    case missing = "找不到随 App 提供的助手运行时。请重新取得完整的 PureGemini.app。"
    case launch = "无法启动本地助手。"
    case timeout = "本地助手响应超时，请重新检查状态。"
    case invalid = "本地助手返回了无法读取的响应。"
    case outputLimit = "本地助手响应超过大小限制。"
    case failed = "本地助手未能完成操作。"
}

private enum Helper {
    private static let outputLimit = 64 * 1024
    private static let queue = DispatchQueue(label: "local.puregemini.helper", qos: .userInitiated)
    private static let launchedBundle = Bundle.main.bundleURL.resolvingSymlinksInPath()
    private static let launchedResources = Bundle.main.resourceURL?.resolvingSymlinksInPath()

    static func run(_ action: Action, arguments: [String] = [], stdinData: Data? = nil, completion: @escaping (Result<Reply, HelperFailure>) -> Void) {
        queue.async {
            let result = invoke(action, arguments: arguments, stdinData: stdinData)
            DispatchQueue.main.async { completion(result) }
        }
    }

    private static func allowedArguments(_ action: Action, _ arguments: [String]) -> Bool {
        if arguments.isEmpty { return true }
        switch action {
        case .projectOpen:
            return arguments.count == 2 && arguments[0] == "--repo"
        case .folderAdopt, .inspectAnyFolder, .openAnyFolder:
            return arguments.count == 2 && arguments[0] == "--folder"
        case .shareFile, .relayAddDir, .relayRemoveDir:
            return arguments.count == 2 && arguments[0] == "--path"
        case .resumePrompt, .compactHandoff, .planToggle, .planLock, .snapshotCreate, .undoTurn, .folderSyncBack:
            return arguments.count == 2 && arguments[0] == "--project"
        case .planUnlock:
            return (arguments.count == 2 && arguments[0] == "--project")
                || (arguments.count == 4 && arguments[0] == "--project" && arguments[2] == "--ttl-minutes")
        case .secretList:
            return arguments.count == 2 && arguments[0] == "--scope"
        case .secretSet:
            return arguments.count == 3 && arguments[0] == "--scope" && arguments[2] == "--dotenv-stdin"
        case .secretDelete:
            return arguments.count == 4 && arguments[0] == "--scope" && arguments[2] == "--key"
        default:
            return false
        }
    }

    private static func invoke(_ action: Action, arguments: [String], stdinData: Data?) -> Result<Reply, HelperFailure> {
        guard allowedArguments(action, arguments) else {
            return .failure(.invalid)
        }
        let flags = ProcessInfo.processInfo.environment
        let resources = managedResources(launched: launchedBundle, home: FileManager.default.homeDirectoryForCurrentUser)
            ?? launchedResources
        guard let python = path(flags["PURE_GEMINI_PYTHON"], fallback: resources?.appendingPathComponent("runtime/python/bin/python3")),
              let helper = path(flags["PURE_GEMINI_HELPER"], fallback: resources?.appendingPathComponent("runtime/app/pure_gemini_desktop.py")),
              FileManager.default.isExecutableFile(atPath: python.path),
              (try? helper.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true else {
            return .failure(.missing)
        }

        let process = Process()
        let pipe = Pipe()
        let reader = pipe.fileHandleForReading
        let descriptor = reader.fileDescriptor
        let descriptorFlags = fcntl(descriptor, F_GETFL)
        guard descriptorFlags >= 0, fcntl(descriptor, F_SETFL, descriptorFlags | O_NONBLOCK) != -1 else {
            return .failure(.launch)
        }
        defer { try? reader.close() }
        process.executableURL = python
        process.arguments = [helper.path, action.rawValue, "--json"] + arguments
        process.currentDirectoryURL = helper.deletingLastPathComponent()
        process.environment = environment(flags, resources: resources)
        var inPipe: Pipe?
        if let stdinData {
            let p = Pipe()
            inPipe = p
            process.standardInput = p
            p.fileHandleForWriting.write(stdinData)
            try? p.fileHandleForWriting.close()
        } else {
            process.standardInput = FileHandle.nullDevice
        }
        _ = inPipe
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
        } catch {
            return .failure(.launch)
        }

        let deadline = ProcessInfo.processInfo.systemUptime + action.timeout
        var output = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while true {
            let completed = !process.isRunning
            while true {
                let count = buffer.withUnsafeMutableBytes { read(descriptor, $0.baseAddress, $0.count) }
                if count > 0 {
                    guard count <= outputLimit - output.count else {
                        stop(process)
                        return .failure(.outputLimit)
                    }
                    output.append(contentsOf: buffer.prefix(count))
                    continue
                }
                if count < 0 && errno == EINTR { continue }
                if count < 0 && errno != EAGAIN && errno != EWOULDBLOCK {
                    stop(process)
                    return .failure(.invalid)
                }
                break
            }
            if completed { break }
            if ProcessInfo.processInfo.systemUptime >= deadline {
                stop(process)
                return .failure(.timeout)
            }
            Thread.sleep(forTimeInterval: 0.025)
        }

        guard let reply = try? JSONDecoder().decode(Reply.self, from: output) else {
            return .failure(process.terminationStatus == 0 ? .invalid : .failed)
        }
        if reply.ok && process.terminationStatus != 0 { return .failure(.failed) }
        return .success(reply)
    }

    private static func stop(_ process: Process) {
        guard process.isRunning else { return }
        process.terminate()
        let deadline = ProcessInfo.processInfo.systemUptime + 0.4
        while process.isRunning && ProcessInfo.processInfo.systemUptime < deadline {
            Thread.sleep(forTimeInterval: 0.025)
        }
        if process.isRunning { kill(process.processIdentifier, SIGKILL) }
    }

    private static func path(_ override: String?, fallback: URL?) -> URL? {
        guard let override else { return fallback }
        guard override.hasPrefix("/") else { return nil }
        return URL(fileURLWithPath: override)
    }

    private static func managedResources(launched: URL, home: URL) -> URL? {
        let support = home.appendingPathComponent("Library/Application Support/PureGemini")
        let releases = support.appendingPathComponent("releases").standardizedFileURL
        let current = support.appendingPathComponent("current")
        guard releaseVersion(launched.resolvingSymlinksInPath(), in: releases) != nil,
              (try? FileManager.default.destinationOfSymbolicLink(atPath: current.path)) != nil else { return nil }
        let app = current.resolvingSymlinksInPath()
        guard let version = releaseVersion(app, in: releases),
              let bundle = Bundle(url: app), bundle.bundleIdentifier == "local.puregemini.companion",
              bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String == version,
              let resources = bundle.resourceURL else { return nil }
        let required = ["runtime/python/bin/python3", "runtime/app/pure_gemini_desktop.py"]
        guard required.allSatisfy({ relative in
            let file = resources.appendingPathComponent(relative).resolvingSymlinksInPath()
            return file.path.hasPrefix(app.path + "/")
                && (try? file.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true
        }) else { return nil }
        return resources
    }

    private static func releaseVersion(_ app: URL, in releases: URL) -> String? {
        let parent = app.deletingLastPathComponent()
        let version = parent.lastPathComponent
        guard app.lastPathComponent == "PureGemini.app",
              parent.deletingLastPathComponent().path == releases.path,
              version.range(of: #"^[0-9]+\.[0-9]+\.[0-9]+$"#, options: .regularExpression) != nil else { return nil }
        return version
    }

    private static func environment(_ inherited: [String: String], resources: URL?) -> [String: String] {
        let allowed = ["USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"]
        var environment = inherited.filter { allowed.contains($0.key) }
        var searchPath = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        if let bundledTools = resources?.appendingPathComponent("bin").path {
            searchPath.insert(bundledTools, at: 0)
        }
        environment["HOME"] = FileManager.default.homeDirectoryForCurrentUser.path
        environment["PATH"] = searchPath.joined(separator: ":")
        environment["PYTHONNOUSERSITE"] = "1"
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        return environment
    }
}

private func readable(_ raw: String?, limit: Int = 180, multiline: Bool = false) -> String {
    guard let raw else { return "" }
    let cleaned = raw.unicodeScalars.filter { scalar in
        if multiline && (scalar == "\n" || scalar == "\t") { return true }
        return !CharacterSet.controlCharacters.contains(scalar)
    }
    return String(String.UnicodeScalarView(cleaned).prefix(limit)).trimmingCharacters(in: .whitespacesAndNewlines)
}

private struct Presentation {
    let label: String
    let color: NSColor

    init(_ label: String, _ color: NSColor = .secondaryLabelColor) {
        self.label = label
        self.color = color
    }

    static let unknown = Presentation("未知")

    static let service: [String: Presentation] = [
        "running": .init("运行中", .systemGreen), "stopped": .init("已暂停"),
        "not-installed": .init("待安装", .systemOrange),
    ]
    static let legacyService: [String: Presentation] = [
        "running": .init("旧版运行中", .systemOrange), "stopped": .init("旧版已停止"),
    ]
    static let gemini: [String: Presentation] = [
        "installed": .init("已安装"), "missing": .init("未找到", .systemOrange),
    ]
    static let connection: [String: Presentation] = [
        "roundtrip-passed": .init("往返已通过", .systemGreen),
        "native-roundtrip-passed": .init("原生命令往返通过", .systemGreen),
        "awaiting-response": .init("等待请求"), "awaiting-confirmation": .init("等待回读确认"),
        "expired": .init("测试已过期", .systemOrange),
        "host-version-changed": .init("版本已变更", .systemOrange),
        "host-version-unknown": .init("版本未知", .systemOrange),
        "client-version-changed": .init("客户端需复验", .systemOrange),
        "client-version-unknown": .init("客户端待修复", .systemOrange),
        "unavailable": .init("无法读取", .systemOrange), "client-observed": .init("客户端自报", .systemOrange),
        "not-verified": .init("待验证", .systemOrange),
    ]
    static let browser: [String: Presentation] = [
        "ready": .init("可用", .systemGreen), "not-started": .init("按需启动"),
        "unavailable": .init("不可用", .systemOrange),
    ]
    static let userBrowser: [String: Presentation] = [
        "ready": .init("已连接", .systemGreen),
        "awaiting-allow": .init("待点 Allow", .systemOrange),
        "not-configured": .init("未开启"),
        "unavailable": .init("不可用", .systemOrange),
    ]
    static let planMode: [String: Presentation] = [
        "locked": .init("🔒 只读讨论锁", .systemOrange),
        "unlocked": .init("🔓 允许执行", .systemGreen),
    ]
    static let update: [String: Presentation] = [
        "available": .init("有可用更新", .controlAccentColor), "up_to_date": .init("已是最新"),
        "no_compatible_release": .init("无兼容版本"), "unavailable": .init("无法检查", .systemOrange),
    ]
}

private final class StatusRow {
    let view: NSStackView
    private let name: String
    private let state = NSTextField(labelWithString: "未知")
    private let detail = NSTextField(labelWithString: "")

    init(_ name: String) {
        self.name = name
        let label = NSTextField(labelWithString: name)
        label.font = .systemFont(ofSize: 13, weight: .medium)
        state.font = .systemFont(ofSize: 12, weight: .semibold)
        detail.font = .systemFont(ofSize: 12)
        detail.textColor = .secondaryLabelColor
        detail.lineBreakMode = .byTruncatingTail
        detail.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        view = NSStackView(views: [label, state, detail])
        view.spacing = 10
        view.alignment = .firstBaseline
        label.widthAnchor.constraint(equalToConstant: 82).isActive = true
        state.widthAnchor.constraint(equalToConstant: 86).isActive = true
        set(.unknown)
    }

    func set(_ presentation: Presentation, detail text: String = "") {
        state.stringValue = presentation.label
        state.textColor = presentation.color
        state.setAccessibilityLabel("\(name)状态：\(presentation.label)")
        detail.stringValue = text
        detail.toolTip = text.isEmpty ? nil : text
    }

    func set(_ component: Component?, using states: [String: Presentation], version: Bool = false) {
        let presentation = states[component?.state ?? ""] ?? .unknown
        let observedVersion = readable(component?.version, limit: 48)
        let message = readable(component?.message)
        let text = version && !observedVersion.isEmpty
            ? [observedVersion, message].filter { !$0.isEmpty }.joined(separator: " · ")
            : message
        set(presentation, detail: text)
    }
}

private enum InstanceLock {
    case acquired(Int32)
    case occupied
    case unavailable

    static func acquire(_ identifier: String) -> Self {
        let capacity = confstr(_CS_DARWIN_USER_TEMP_DIR, nil, 0)
        guard capacity > 0 else { return .unavailable }
        var directory = [CChar](repeating: 0, count: capacity)
        let count = confstr(_CS_DARWIN_USER_TEMP_DIR, &directory, capacity)
        guard count > 0 && count <= capacity else { return .unavailable }
        let file = URL(fileURLWithPath: String(cString: directory), isDirectory: true)
            .appendingPathComponent("\(identifier).lock")
        let descriptor = open(file.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else { return .unavailable }
        var info = stat()
        guard fstat(descriptor, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG, info.st_uid == getuid() else {
            close(descriptor)
            return .unavailable
        }
        if flock(descriptor, LOCK_EX | LOCK_NB) == 0 { return .acquired(descriptor) }
        let occupied = errno == EWOULDBLOCK
        close(descriptor)
        return occupied ? .occupied : .unavailable
    }
}

private final class Companion: NSObject, NSApplicationDelegate, NSMenuDelegate, NSWindowDelegate {
    private static let showRequest = Notification.Name("local.puregemini.companion.show")
    private var instanceDescriptor: Int32?
    private var statusItem: NSStatusItem?
    private let menuStatus = NSMenuItem(title: "状态未检查", action: nil, keyEquivalent: "")
    private var window: NSWindow?
    private var refreshTimer: Timer?
    private var inFlight: Action?
    private var status: Status?
    private var checkedUpdate: Component?
    private let version = NSTextField(labelWithString: "")
    private let service = StatusRow("服务")
    private let gemini = StatusRow("Gemini")
    private let connection = StatusRow("接入")
    private let userChrome = StatusRow("日常 Chrome")
    private let userChromeBeta = StatusRow("Chrome Beta")
    private let planModeRow = StatusRow("安全模式")
    private let browser = StatusRow("专用浏览器")
    private let activity = StatusRow("活跃任务")
    private let update = StatusRow("更新")
    private let notice = NSTextField(wrappingLabelWithString: "")
    private let statusNotice = NSTextField(wrappingLabelWithString: "")
    private var buttons: [Action: NSButton] = [:]
    private var instructions: NSWindow?
    private var instructionText = ""
    private var selectingProject = false
    private var onboardingMenuItem: NSMenuItem?
    private var openAnyFolderMenuItem: NSMenuItem?
    private var projectMenuItem: NSMenuItem?
    private var adoptFolderMenuItem: NSMenuItem?
    private var planToggleMenuItem: NSMenuItem?
    private var toolsDrawerItem: NSMenuItem?
    private let toolsDrawerMenu = NSMenu()
    private var settingsDrawerItem: NSMenuItem?
    private let settingsDrawerMenu = NSMenu()
    private var browserSubmenuItem: NSMenuItem?
    private let browserSubmenu = NSMenu()
    private var browserOpenMenuItem: NSMenuItem?
    private var checkUpdatesMenuItem: NSMenuItem?
    private var planSubmenuItem: NSMenuItem?
    private let planSubmenu = NSMenu()
    private var snapshotSubmenuItem: NSMenuItem?
    private let snapshotSubmenu = NSMenu()
    private var undoSubmenuItem: NSMenuItem?
    private let undoSubmenu = NSMenu()
    private var resumeSubmenuItem: NSMenuItem?
    private let resumeSubmenu = NSMenu()
    private var handoffSubmenuItem: NSMenuItem?
    private let handoffSubmenu = NSMenu()
    private var geminiHealthSubmenuItem: NSMenuItem?
    private let geminiHealthSubmenu = NSMenu()
    private var syncBackSubmenuItem: NSMenuItem?
    private let syncBackSubmenu = NSMenu()
    private var relaySubmenuItem: NSMenuItem?
    private let relaySubmenu = NSMenu()
    private var secretVaultMenuItem: NSMenuItem?
    private var connectChromeMenuItem: NSMenuItem?
    private var connectBetaMenuItem: NSMenuItem?
    private var resumePromptMenuItem: NSMenuItem?
    private var setupMenuItem: NSMenuItem?
    private var setupSheet: NSWindow?
    private var setupSummary: SetupSummary?
    private var setupWanted = false
    private var offeredSetup = false
    private var returnToSetup = false
    private let setupNotice = NSTextField(wrappingLabelWithString: "")
    private var setupLabels: [NSTextField] = []
    private var setupControls: [String: NSButton] = [:]

    func applicationDidFinishLaunching(_ notification: Notification) {
        let arguments = ProcessInfo.processInfo.arguments
        let showAtLaunch = !arguments.contains("--background") || arguments.contains("--show")
        if let identifier = Bundle.main.bundleIdentifier {
            let notifications = DistributedNotificationCenter.default()
            if !claimInstance(identifier) {
                if showAtLaunch {
                    notifications.postNotificationName(Self.showRequest, object: identifier, userInfo: nil, deliverImmediately: true)
                }
                NSApp.terminate(nil)
                return
            }
            notifications.addObserver(self, selector: #selector(receiveShowRequest(_:)), name: Self.showRequest, object: identifier)
        }
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.autosaveName = "PureGeminiStatusItem"
        if let button = item.button {
            let icon = NSImage(systemSymbolName: "bolt.circle", accessibilityDescription: "Pure Gemini")
            icon?.isTemplate = true
            button.image = icon
            button.toolTip = "Pure Gemini"
            button.setAccessibilityLabel("Pure Gemini")
        }
        for sub in [toolsDrawerMenu, settingsDrawerMenu, browserSubmenu, planSubmenu, snapshotSubmenu, undoSubmenu, handoffSubmenu, resumeSubmenu, geminiHealthSubmenu, syncBackSubmenu, relaySubmenu] {
            sub.autoenablesItems = false
        }

        let menu = NSMenu()
        menu.delegate = self
        menu.autoenablesItems = false

        // 0. Live status line
        menuStatus.isEnabled = false
        menu.addItem(menuStatus)
        menu.addItem(.separator())

        // 1. First-time onboarding (auto-hides once installed + connected)
        let onboarding = menu.addItem(withTitle: "🚀 新手 3 步接入 Gemini…", action: #selector(showSetup), keyEquivalent: "")
        onboarding.target = self
        onboardingMenuItem = onboarding

        // 2. Unified smart folder opener (auto-detects Git repo vs plain folder)
        let openAny = menu.addItem(withTitle: "📁 打开项目文件夹…", action: #selector(chooseAnyFolder), keyEquivalent: "")
        openAny.target = self
        openAnyFolderMenuItem = openAny

        // 3. Compact handoff & anti-lag continuation
        let handoffRoot = menu.addItem(withTitle: "✨ 换新对话继续（防卡顿）", action: nil, keyEquivalent: "")
        handoffRoot.submenu = handoffSubmenu
        handoffSubmenuItem = handoffRoot

        menu.addItem(.separator())

        // 4. Drawer 1: Tools & Safety
        let undoRoot = toolsDrawerMenu.addItem(withTitle: "↩️ 撤销刚才的改动", action: nil, keyEquivalent: "")
        undoRoot.submenu = undoSubmenu
        undoSubmenuItem = undoRoot

        let snapRoot = toolsDrawerMenu.addItem(withTitle: "📸 手动保存快照", action: nil, keyEquivalent: "")
        snapRoot.submenu = snapshotSubmenu
        snapshotSubmenuItem = snapRoot

        let planToggle = toolsDrawerMenu.addItem(withTitle: "🔒 只读讨论锁（防 AI 改文件）", action: nil, keyEquivalent: "")
        planToggle.submenu = planSubmenu
        planSubmenuItem = planToggle

        let secretItem = toolsDrawerMenu.addItem(withTitle: "🔑 API 密钥保险箱…", action: #selector(openSecretVaultDialog), keyEquivalent: "")
        secretItem.target = self
        secretVaultMenuItem = secretItem

        let relayRoot = toolsDrawerMenu.addItem(withTitle: "📎 临时共享与白名单中转", action: nil, keyEquivalent: "")
        relayRoot.submenu = relaySubmenu
        relaySubmenuItem = relayRoot

        let syncRoot = toolsDrawerMenu.addItem(withTitle: "📤 同步改动回原目录", action: nil, keyEquivalent: "")
        syncRoot.submenu = syncBackSubmenu
        syncBackSubmenuItem = syncRoot

        toolsDrawerMenu.addItem(.separator())

        let connectChrome = browserSubmenu.addItem(withTitle: "连接日常 Chrome（已登录）", action: #selector(connectDailyChromeFromMenu), keyEquivalent: "")
        connectChrome.target = self
        connectChromeMenuItem = connectChrome
        let connectBeta = browserSubmenu.addItem(withTitle: "连接 Chrome Beta（隔离）", action: #selector(connectChromeBetaFromMenu), keyEquivalent: "")
        connectBeta.target = self
        connectBetaMenuItem = connectBeta
        let openDedicated = browserSubmenu.addItem(withTitle: "打开专用浏览器", action: #selector(openDedicatedBrowserFromMenu), keyEquivalent: "")
        openDedicated.target = self
        browserOpenMenuItem = openDedicated

        let browserRoot = toolsDrawerMenu.addItem(withTitle: "🌐 连接 Chrome 浏览器", action: nil, keyEquivalent: "")
        browserRoot.submenu = browserSubmenu
        browserSubmenuItem = browserRoot

        let geminiHealthRoot = toolsDrawerMenu.addItem(withTitle: "🩺 Gemini 卡死修复", action: nil, keyEquivalent: "")
        geminiHealthRoot.submenu = geminiHealthSubmenu
        geminiHealthSubmenuItem = geminiHealthRoot

        let toolsItem = menu.addItem(withTitle: "🛠️ 工具与安全", action: nil, keyEquivalent: "")
        toolsItem.submenu = toolsDrawerMenu
        toolsDrawerItem = toolsItem

        // 5. Drawer 2: Settings & Advanced
        let setupInDrawer = settingsDrawerMenu.addItem(withTitle: "🚀 新手 3 步接入向导…", action: #selector(showSetup), keyEquivalent: "")
        setupInDrawer.target = self
        setupMenuItem = setupInDrawer

        let exportSkill = settingsDrawerMenu.addItem(withTitle: "📦 导出技能包到桌面（Gemini Skills）", action: #selector(exportSkillZipToDesktop), keyEquivalent: "")
        exportSkill.target = self

        let revealWs = settingsDrawerMenu.addItem(withTitle: "📂 打开工作区目录（ag-workspaces）", action: #selector(revealWorkspacesInFinder), keyEquivalent: "")
        revealWs.target = self

        settingsDrawerMenu.addItem(.separator())

        let show = settingsDrawerMenu.addItem(withTitle: "🪟 打开完整控制台（诊断 / 修复 / 更新）", action: #selector(showWindow), keyEquivalent: "")
        show.target = self

        let checkUpd = settingsDrawerMenu.addItem(withTitle: "🔄 检查更新", action: #selector(checkUpdatesFromMenu), keyEquivalent: "")
        checkUpd.target = self
        checkUpdatesMenuItem = checkUpd

        let settingsItem = menu.addItem(withTitle: "⚙️ 设置与高级", action: nil, keyEquivalent: "")
        settingsItem.submenu = settingsDrawerMenu
        settingsDrawerItem = settingsItem

        menu.addItem(.separator())
        let quit = menu.addItem(withTitle: "退出 Pure Gemini", action: #selector(quitCompanion), keyEquivalent: "q")
        quit.target = self
        item.menu = menu
        statusItem = item
        rebuildProjectSubmenus()
        if showAtLaunch { showWindow() }
    }

    deinit {
        if let instanceDescriptor { close(instanceDescriptor) }
    }

    private func claimInstance(_ identifier: String) -> Bool {
        switch InstanceLock.acquire(identifier) {
        case .acquired(let descriptor):
            instanceDescriptor = descriptor
            return true
        case .occupied:
            return false
        case .unavailable:
            return !hasEarlierInstance(identifier)
        }
    }

    private func hasEarlierInstance(_ identifier: String) -> Bool {
        let current = NSRunningApplication.current
        let started = current.launchDate ?? .distantPast
        return NSRunningApplication.runningApplications(withBundleIdentifier: identifier).contains { other in
            guard other.processIdentifier != current.processIdentifier, !other.isTerminated else { return false }
            return (other.launchDate ?? .distantPast, other.processIdentifier) < (started, current.processIdentifier)
        }
    }

    @objc private func receiveShowRequest(_ notification: Notification) {
        DispatchQueue.main.async { [weak self] in self?.showWindow() }
    }

    func menuWillOpen(_ menu: NSMenu) {
        run(.status)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow()
        return false
    }

    @objc private func quitCompanion() {
        NSApp.terminate(nil)
    }

    @objc private func exportSkillZipToDesktop() {
        guard let bundled = Bundle.main.resourceURL?.appendingPathComponent("skills/pure-gemini-v4-skill.zip"),
              FileManager.default.fileExists(atPath: bundled.path) else {
            let ver = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "latest"
            let alert = NSAlert()
            alert.messageText = "未找到内置技能包"
            alert.informativeText = "可从 GitHub Releases 下载 pure-gemini-v4-skill-v\(ver).zip 并上传至 Gemini Desktop 的 Skills Manager。"
            alert.runModal()
            return
        }
        let desktop = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Desktop")
        let dest = desktop.appendingPathComponent("pure-gemini-v4-skill.zip")
        do {
            if FileManager.default.fileExists(atPath: dest.path) {
                try FileManager.default.removeItem(at: dest)
            }
            try FileManager.default.copyItem(at: bundled, to: dest)
            NSWorkspace.shared.activateFileViewerSelecting([dest])
        } catch {
            NSWorkspace.shared.activateFileViewerSelecting([bundled])
        }
    }

    @objc private func revealWorkspacesInFinder() {
        let ws = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("ag-workspaces")
        try? FileManager.default.createDirectory(at: ws, withIntermediateDirectories: true)
        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: ws.path)
    }

    @objc private func showWindow() {
        _ = revealWindow()
        run(.status)
    }

    @objc private func connectDailyChromeFromMenu() {
        _ = revealWindow()
        run(.chromeConnect)
    }

    @objc private func connectChromeBetaFromMenu() {
        _ = revealWindow()
        run(.chromeBetaConnect)
    }

    @objc private func openDedicatedBrowserFromMenu() {
        _ = revealWindow()
        run(.browserOpen)
    }

    @objc private func checkUpdatesFromMenu() {
        _ = revealWindow()
        run(.checkUpdates)
    }

    @objc private func copyResumePromptFromMenu() {
        _ = revealWindow()
        run(.resumePrompt)
    }

    @objc private func togglePlanModeFromMenu() {
        _ = revealWindow()
        run(.planToggle)
    }

    @objc private func lockSingleProject(_ sender: NSMenuItem) {
        guard let proj = sender.representedObject as? String, !proj.isEmpty else { return }
        _ = revealWindow()
        run(.planLock, arguments: ["--project", proj])
    }

    @objc private func unlockSingleProject(_ sender: NSMenuItem) {
        guard let proj = sender.representedObject as? String, !proj.isEmpty else { return }
        _ = revealWindow()
        run(.planUnlock, arguments: ["--project", proj])
    }

    @objc private func timedUnlockSingleProject(_ sender: NSMenuItem) {
        guard let proj = sender.representedObject as? String, !proj.isEmpty else { return }
        _ = revealWindow()
        run(.planUnlock, arguments: ["--project", proj, "--ttl-minutes", "30"])
    }

    @objc private func snapshotSingleProject(_ sender: NSMenuItem) {
        guard let proj = sender.representedObject as? String, !proj.isEmpty else { return }
        _ = revealWindow()
        run(.snapshotCreate, arguments: ["--project", proj])
    }

    @objc private func copyProjectResumePrompt(_ sender: NSMenuItem) {
        let proj = (sender.representedObject as? String) ?? ""
        _ = revealWindow()
        if proj.isEmpty {
            run(.resumePrompt)
        } else {
            run(.resumePrompt, arguments: ["--project", proj])
        }
    }

    @objc private func compactHandoffProject(_ sender: NSMenuItem) {
        let proj = (sender.representedObject as? String) ?? ""
        if proj.isEmpty {
            run(.compactHandoff)
        } else {
            run(.compactHandoff, arguments: ["--project", proj])
        }
    }

    @objc private func reconnectGeminiFromMenu() {
        run(.geminiReconnect)
    }

    @objc private func toggleGeminiAutoHealFromMenu() {
        run(.geminiAutoHealToggle)
    }

    @objc private func chooseFileToShare() {
        guard inFlight == nil, !selectingProject, instructions == nil, setupSheet == nil else { return }
        let panel = revealWindow()
        let picker = NSOpenPanel()
        picker.title = "临时共享文件或目录给 Gemini"
        picker.prompt = "临时共享"
        picker.message = "只读拷贝到 ~/ag-workspaces/_shared/（按批次存放，24 小时后自动清理；已默认显示隐藏文件）。"
        picker.canChooseFiles = true
        picker.canChooseDirectories = true
        picker.allowsMultipleSelection = false
        picker.canCreateDirectories = false
        picker.showsHiddenFiles = true
        selectingProject = true
        renderButtons()
        picker.beginSheetModal(for: panel) { [weak self] response in
            guard let self else { return }
            self.selectingProject = false
            self.renderButtons()
            guard response == .OK, let url = picker.url, url.isFileURL else { return }
            self.run(.shareFile, arguments: ["--path", url.path])
        }
    }

    @objc private func clearSharedFromMenu() {
        run(.clearShared)
    }

    @objc private func toggleReadRelayFromMenu() {
        run(.relayToggle)
    }

    @objc private func chooseRelayAllowDir() {
        guard inFlight == nil, !selectingProject, instructions == nil, setupSheet == nil else { return }
        let panel = revealWindow()
        let picker = NSOpenPanel()
        picker.title = "添加白名单只读目录"
        picker.prompt = "加入白名单"
        picker.message = "仅放行你选中的具体子目录（如 ~/.gemini/antigravity、~/.claude/skills、~/.codex/skills），始终硬拦凭据与数据库文件。"
        picker.canChooseFiles = false
        picker.canChooseDirectories = true
        picker.allowsMultipleSelection = false
        picker.canCreateDirectories = false
        picker.showsHiddenFiles = true
        selectingProject = true
        renderButtons()
        picker.beginSheetModal(for: panel) { [weak self] response in
            guard let self else { return }
            self.selectingProject = false
            self.renderButtons()
            guard response == .OK, let url = picker.url, url.isFileURL else { return }
            self.run(.relayAddDir, arguments: ["--path", url.path])
        }
    }

    @objc private func removeRelayAllowDir(_ sender: NSMenuItem) {
        guard let dirPath = sender.representedObject as? String, !dirPath.isEmpty else { return }
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = "移除白名单只读目录？"
        alert.informativeText = "移除后 Gemini 将无法通过只读中转访问：\n\(dirPath)"
        alert.addButton(withTitle: "移除")
        alert.addButton(withTitle: "取消")
        if alert.runModal() == .alertFirstButtonReturn {
            run(.relayRemoveDir, arguments: ["--path", dirPath])
        }
    }

    @objc private func undoProjectTurn(_ sender: NSMenuItem) {
        guard let proj = sender.representedObject as? String, !proj.isEmpty else { return }
        _ = revealWindow()
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "确认一键撤销「\(proj)」本轮改动？"
        alert.informativeText = "将无损恢复到解锁执行前的最近快照，同时自动保留当前改动的安全备份以防误撤。"
        alert.addButton(withTitle: "确认撤销")
        alert.addButton(withTitle: "取消")
        if alert.runModal() == .alertFirstButtonReturn {
            run(.undoTurn, arguments: ["--project", proj])
        }
    }

    @objc private func syncBackProject(_ sender: NSMenuItem) {
        guard let proj = sender.representedObject as? String, !proj.isEmpty else { return }
        _ = revealWindow()
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = "同步「\(proj)」回原始目录？"
        alert.informativeText = "会先自动备份原目录再覆盖同步改动。"
        alert.addButton(withTitle: "同步回原目录")
        alert.addButton(withTitle: "取消")
        if alert.runModal() == .alertFirstButtonReturn {
            run(.folderSyncBack, arguments: ["--project", proj])
        }
    }

    @objc private func chooseFolderToAdopt() {
        guard inFlight == nil, !selectingProject, instructions == nil, setupSheet == nil else { return }
        let panel = revealWindow()
        let picker = NSOpenPanel()
        picker.title = "纳管任意普通文件夹"
        picker.prompt = "纳管目录"
        picker.message = "选 ~/ag-workspaces 内的目录会就地纳管；选外部目录会 APFS 克隆进工作槽隔离，绝不使用逃逸软链。"
        picker.canChooseFiles = false
        picker.canChooseDirectories = true
        picker.allowsMultipleSelection = false
        picker.canCreateDirectories = false
        selectingProject = true
        renderButtons()
        picker.beginSheetModal(for: panel) { [weak self] response in
            guard let self else { return }
            self.selectingProject = false
            self.renderButtons()
            guard response == .OK, let url = picker.url, url.isFileURL else { return }
            self.run(.folderAdopt, arguments: ["--folder", url.path])
        }
    }

    @objc private func openSecretVaultDialog() {
        guard inFlight == nil, !selectingProject else { return }
        _ = revealWindow()
        let alert = NSAlert()
        alert.messageText = "本机密钥保险箱（不经过云端对话框）"
        alert.informativeText = "密钥仅存于本机 0o600 私有区，自动注入子进程并动态精确脱敏防回流。每行输入 KEY=VALUE："
        let accessory = NSStackView()
        accessory.orientation = .vertical
        accessory.alignment = .leading
        accessory.spacing = 8
        accessory.frame = NSRect(x: 0, y: 0, width: 380, height: 148)

        let scopePopup = NSPopUpButton(frame: .zero, pullsDown: false)
        scopePopup.addItem(withTitle: "global（全部项目共享）")
        for proj in status?.projects ?? [] {
            scopePopup.addItem(withTitle: proj.name)
        }
        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 380, height: 110))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder
        let textView = NSTextView(frame: NSRect(x: 0, y: 0, width: 380, height: 110))
        textView.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
        textView.isEditable = true
        textView.string = ""
        scroll.documentView = textView
        accessory.addArrangedSubview(scopePopup)
        accessory.addArrangedSubview(scroll)
        scopePopup.widthAnchor.constraint(equalToConstant: 380).isActive = true
        scroll.widthAnchor.constraint(equalToConstant: 380).isActive = true
        scroll.heightAnchor.constraint(equalToConstant: 110).isActive = true
        alert.accessoryView = accessory
        alert.addButton(withTitle: "安全保存")
        alert.addButton(withTitle: "查看已有键名")
        alert.addButton(withTitle: "取消")

        let resp = alert.runModal()
        let selectedIdx = scopePopup.indexOfSelectedItem
        let scopeName = selectedIdx <= 0 ? "global" : (scopePopup.titleOfSelectedItem ?? "global")
        if resp == .alertFirstButtonReturn {
            let raw = textView.string.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !raw.isEmpty, let data = raw.data(using: .utf8) else {
                setNotice("请输入至少一行 KEY=VALUE。", error: true)
                return
            }
            run(.secretSet, arguments: ["--scope", scopeName, "--dotenv-stdin"], stdinData: data)
        } else if resp == .alertSecondButtonReturn {
            run(.secretList, arguments: ["--scope", scopeName])
        }
    }

    private func rebuildProjectSubmenus() {
        let idle = inFlight == nil && !selectingProject && instructions == nil && setupSheet == nil
        let projects = status?.projects ?? []
        let activeProjects = projects.filter { $0.isArchived != true }
        let archivedProjects = projects.filter { $0.isArchived == true }
        let isPlanLocked = status?.planMode?.state == "locked"

        // 1. Per-Project Plan Mode & Timed Unlock Submenu
        planSubmenu.removeAllItems()
        let globalItem = NSMenuItem(
            title: isPlanLocked ? "🔓 解锁全部项目（自动打快照）" : "🔒 锁全部非守护项目（自动豁免后台守护目录）",
            action: #selector(togglePlanModeFromMenu),
            keyEquivalent: ""
        )
        globalItem.target = self
        globalItem.isEnabled = idle
        planSubmenu.addItem(globalItem)
        if !activeProjects.isEmpty {
            planSubmenu.addItem(.separator())
            for proj in activeProjects {
                if proj.planLocked == true {
                    let unlockTimed = NSMenuItem(
                        title: "⏳ 放行 \(proj.name) 30 分钟（到期自动复锁）",
                        action: #selector(timedUnlockSingleProject(_:)),
                        keyEquivalent: ""
                    )
                    unlockTimed.target = self
                    unlockTimed.representedObject = proj.name
                    unlockTimed.isEnabled = idle
                    planSubmenu.addItem(unlockTimed)

                    let unlockPerm = NSMenuItem(
                        title: "🔓 长期解锁 \(proj.name)",
                        action: #selector(unlockSingleProject(_:)),
                        keyEquivalent: ""
                    )
                    unlockPerm.target = self
                    unlockPerm.representedObject = proj.name
                    unlockPerm.isEnabled = idle
                    planSubmenu.addItem(unlockPerm)
                } else {
                    let isDaemon = proj.daemonExempt == true
                    let ttlLeft = proj.timedUnlockRemainingMin ?? 0
                    let suffix = isDaemon ? "（🛡️后台守护已豁免全局锁）" : (ttlLeft > 0 ? "（⏳剩\(ttlLeft)分自动复锁）" : "")
                    let lockOne = NSMenuItem(
                        title: "🔒 仅锁定 \(proj.name)\(suffix)",
                        action: #selector(lockSingleProject(_:)),
                        keyEquivalent: ""
                    )
                    lockOne.target = self
                    lockOne.representedObject = proj.name
                    lockOne.isEnabled = idle
                    planSubmenu.addItem(lockOne)
                }
            }
        }

        // 2. Manual Snapshot Submenu
        snapshotSubmenu.removeAllItems()
        if activeProjects.isEmpty {
            let emptySnap = NSMenuItem(title: "暂无活跃项目", action: nil, keyEquivalent: "")
            emptySnap.isEnabled = false
            snapshotSubmenu.addItem(emptySnap)
        } else {
            for proj in activeProjects {
                let dirty = proj.dirtyCount ?? 0
                let dStr = dirty > 0 ? " · \(dirty) 改动" : ""
                let item = NSMenuItem(title: "📸 保存 \(proj.name) 快照\(dStr)", action: #selector(snapshotSingleProject(_:)), keyEquivalent: "")
                item.target = self
                item.representedObject = proj.name
                item.isEnabled = idle
                snapshotSubmenu.addItem(item)
            }
        }

        // 3a. Compact Handoff Submenu (Snapshot + Compact Prompt + Reset Fatigue + Focus Gemini)
        handoffSubmenu.removeAllItems()
        let overviewHandoff = NSMenuItem(
            title: "✨ 全局无损换窗交接（复制后按 Cmd+N / Cmd+V）",
            action: #selector(compactHandoffProject(_:)),
            keyEquivalent: ""
        )
        overviewHandoff.target = self
        overviewHandoff.representedObject = ""
        overviewHandoff.isEnabled = idle
        handoffSubmenu.addItem(overviewHandoff)
        if !activeProjects.isEmpty {
            handoffSubmenu.addItem(.separator())
            for proj in activeProjects {
                let fat = proj.sessionFatigue
                let turns = fat?.turnCount ?? 0
                let rec = fat?.recommended == true
                let tag = rec ? "🟡 建议换窗" : (turns > 0 ? "\(turns) 轮" : "就绪")
                let item = NSMenuItem(
                    title: "✨ \(proj.name)（\(tag) · 打快照并换新窗）",
                    action: #selector(compactHandoffProject(_:)),
                    keyEquivalent: ""
                )
                item.target = self
                item.representedObject = proj.name
                item.isEnabled = idle
                handoffSubmenu.addItem(item)
            }
        }
        handoffSubmenu.addItem(.separator())
        let resumeNested = NSMenuItem(title: "📋 仅复制续接口令（不重置计数）", action: nil, keyEquivalent: "")
        resumeNested.submenu = resumeSubmenu
        resumeSubmenuItem = resumeNested
        handoffSubmenu.addItem(resumeNested)

        // 3b. Gemini Client Connection Health & Auto-Heal Submenu
        geminiHealthSubmenu.removeAllItems()
        let gh = status?.geminiHealth
        let ghMsg = readable(gh?.message, limit: 64)
        let ghInfo = NSMenuItem(title: ghMsg.isEmpty ? "状态：正在监测 Gemini 客户端" : ghMsg, action: nil, keyEquivalent: "")
        ghInfo.isEnabled = false
        geminiHealthSubmenu.addItem(ghInfo)
        geminiHealthSubmenu.addItem(.separator())
        let reconnectItem = NSMenuItem(
            title: "🔄 重启 Gemini 修复卡死（重建长连接）",
            action: #selector(reconnectGeminiFromMenu),
            keyEquivalent: ""
        )
        reconnectItem.target = self
        reconnectItem.isEnabled = idle
        geminiHealthSubmenu.addItem(reconnectItem)
        let autoHealOn = gh?.autoHealEnabled == true
        let autoHealItem = NSMenuItem(
            title: "⚡ 自动修复僵死的 Gemini（默认关）",
            action: #selector(toggleGeminiAutoHealFromMenu),
            keyEquivalent: ""
        )
        autoHealItem.target = self
        autoHealItem.state = autoHealOn ? .on : .off
        autoHealItem.isEnabled = idle
        geminiHealthSubmenu.addItem(autoHealItem)

        // 3. Resume Prompt Submenu (Active top + Archived folded)
        resumeSubmenu.removeAllItems()
        let overview = NSMenuItem(title: "总览口令（全部活跃项目）", action: #selector(copyProjectResumePrompt(_:)), keyEquivalent: "")
        overview.target = self
        overview.representedObject = ""
        overview.isEnabled = idle
        resumeSubmenu.addItem(overview)
        if !activeProjects.isEmpty {
            resumeSubmenu.addItem(.separator())
            for proj in activeProjects {
                let badge: String
                if proj.planLocked == true {
                    badge = "🔒"
                } else if (proj.timedUnlockRemainingMin ?? 0) > 0 {
                    badge = "⏳"
                } else if proj.daemonExempt == true {
                    badge = "🛡️"
                } else {
                    badge = "🔓"
                }
                let step = readable(proj.currentStep, limit: 22)
                let dirty = proj.dirtyCount ?? 0
                let meta = !step.isEmpty ? step : (dirty > 0 ? "\(dirty) 处改动" : "")
                let title = meta.isEmpty ? "\(badge) \(proj.name)" : "\(badge) \(proj.name) · \(meta)"
                let item = NSMenuItem(title: title, action: #selector(copyProjectResumePrompt(_:)), keyEquivalent: "")
                item.target = self
                item.representedObject = proj.name
                item.isEnabled = idle
                resumeSubmenu.addItem(item)
            }
        }
        if !archivedProjects.isEmpty {
            resumeSubmenu.addItem(.separator())
            let archRoot = NSMenuItem(title: "📦 历史/归档项目（\(archivedProjects.count)）", action: nil, keyEquivalent: "")
            let archMenu = NSMenu()
            for proj in archivedProjects {
                let item = NSMenuItem(title: proj.name, action: #selector(copyProjectResumePrompt(_:)), keyEquivalent: "")
                item.target = self
                item.representedObject = proj.name
                item.isEnabled = idle
                archMenu.addItem(item)
            }
            archRoot.submenu = archMenu
            resumeSubmenu.addItem(archRoot)
        }

        // 4. Undo Turn Submenu
        undoSubmenu.removeAllItems()
        let undoable = projects.filter { $0.hasSnapshot == true }
        if undoable.isEmpty {
            let empty = NSMenuItem(title: "暂无可撤销快照（复制续接口令或手动保存快照后可用）", action: nil, keyEquivalent: "")
            empty.isEnabled = false
            undoSubmenu.addItem(empty)
        } else {
            for proj in undoable {
                let ts = readable(proj.latestSnapshotAt, limit: 19)
                let title = ts.isEmpty ? "撤销 \(proj.name)" : "撤销 \(proj.name)（\(ts)）"
                let item = NSMenuItem(title: title, action: #selector(undoProjectTurn(_:)), keyEquivalent: "")
                item.target = self
                item.representedObject = proj.name
                item.isEnabled = idle
                undoSubmenu.addItem(item)
            }
        }

        // 5. Sync-Back Submenu
        syncBackSubmenu.removeAllItems()
        let imported = projects.filter { $0.kind == "managed_dir" && !($0.originDir ?? "").isEmpty }
        syncBackSubmenuItem?.isHidden = imported.isEmpty
        for proj in imported {
            let item = NSMenuItem(title: "同步 \(proj.name) 回原目录", action: #selector(syncBackProject(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = proj.name
            item.isEnabled = idle
            syncBackSubmenu.addItem(item)
        }

        // 6. Temporary Share & Allowlist Read-Only Relay Submenu
        relaySubmenu.removeAllItems()
        let rr = status?.readRelay
        let sharedCount = rr?.shared?.batchCount ?? 0
        let relayOn = rr?.enabled == true
        let allowDirs = rr?.allowDirs ?? []
        let homePath = FileManager.default.homeDirectoryForCurrentUser.path

        let shareItem = NSMenuItem(
            title: "📎 临时共享文件/目录给 Gemini…",
            action: #selector(chooseFileToShare),
            keyEquivalent: ""
        )
        shareItem.target = self
        shareItem.isEnabled = idle
        relaySubmenu.addItem(shareItem)

        let clearLabel = sharedCount > 0 ? "🧹 清空临时共享区（_shared · \(sharedCount) 批）" : "🧹 清空临时共享区（当前为空）"
        let clearItem = NSMenuItem(title: clearLabel, action: #selector(clearSharedFromMenu), keyEquivalent: "")
        clearItem.target = self
        clearItem.isEnabled = idle && sharedCount > 0
        relaySubmenu.addItem(clearItem)

        relaySubmenu.addItem(.separator())

        let toggleItem = NSMenuItem(
            title: "⚡ 启用白名单只读中转（默认关）",
            action: #selector(toggleReadRelayFromMenu),
            keyEquivalent: ""
        )
        toggleItem.target = self
        toggleItem.state = relayOn ? .on : .off
        toggleItem.isEnabled = idle
        relaySubmenu.addItem(toggleItem)

        let addDirItem = NSMenuItem(
            title: "📂 添加白名单只读目录…",
            action: #selector(chooseRelayAllowDir),
            keyEquivalent: ""
        )
        addDirItem.target = self
        addDirItem.isEnabled = idle
        relaySubmenu.addItem(addDirItem)

        let listRoot = NSMenuItem(
            title: "📋 已放行白名单目录（\(allowDirs.count)）",
            action: nil,
            keyEquivalent: ""
        )
        let listMenu = NSMenu()
        listMenu.autoenablesItems = false
        if allowDirs.isEmpty {
            let emptyDir = NSMenuItem(title: "尚未添加白名单目录", action: nil, keyEquivalent: "")
            emptyDir.isEnabled = false
            listMenu.addItem(emptyDir)
        } else {
            for d in allowDirs {
                let display = d.hasPrefix(homePath + "/") ? "~/" + String(d.dropFirst(homePath.count + 1)) : d
                let rmItem = NSMenuItem(title: "✕ 移除：\(display)", action: #selector(removeRelayAllowDir(_:)), keyEquivalent: "")
                rmItem.target = self
                rmItem.representedObject = d
                rmItem.isEnabled = idle
                listMenu.addItem(rmItem)
            }
        }
        listRoot.submenu = listMenu
        relaySubmenu.addItem(listRoot)
    }

    private func revealWindow() -> NSWindow {
        let panel = window ?? makeWindow()
        window = panel
        if #available(macOS 14, *) {
            NSApp.activate()
        } else {
            NSApp.activate(ignoringOtherApps: true)
        }
        if panel.isMiniaturized { panel.deminiaturize(nil) }
        panel.makeKeyAndOrderFront(nil)
        if refreshTimer == nil {
            let timer = Timer(timeInterval: 30, repeats: true) { [weak self] _ in
                self?.refreshVisibleWindow()
            }
            refreshTimer = timer
            RunLoop.main.add(timer, forMode: .common)
        }
        return panel
    }

    func windowWillClose(_ notification: Notification) {
        refreshTimer?.invalidate()
        refreshTimer = nil
        closeSetup()
    }

    func windowDidDeminiaturize(_ notification: Notification) {
        refreshVisibleWindow()
    }

    private func refreshVisibleWindow() {
        guard let window, window.isVisible, !window.isMiniaturized,
              window.occlusionState.contains(.visible) else { return }
        run(setupSheet != nil ? .setup : .status)
    }

    private func makeWindow() -> NSWindow {
        let frame = NSRect(x: 0, y: 0, width: 512, height: 610)
        let panel = NSWindow(contentRect: frame, styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        panel.title = "Pure Gemini 助手"
        panel.isReleasedWhenClosed = false
        panel.delegate = self
        panel.center()
        let header = NSTextField(labelWithString: "Pure Gemini")
        header.font = .systemFont(ofSize: 24, weight: .semibold)
        header.setContentHuggingPriority(.defaultLow, for: .horizontal)
        version.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
        version.textColor = .secondaryLabelColor
        let heading = NSStackView(views: [header, version])
        heading.alignment = .firstBaseline
        let openAnyEntry = makeButton(.openAnyFolder)
        openAnyEntry.toolTip = "自动识别 Git 仓库（隔离工作区）或普通文件夹（安全纳管），并复制 Gemini 开场说明。"
        let handoffEntry = makeButton(.compactHandoff)
        handoffEntry.toolTip = "老对话变卡时一键打快照、整理紧凑交接口令并切到 Gemini 开新对话继续。"
        let rows = stack([service.view, planModeRow.view, gemini.view, connection.view, userChrome.view, userChromeBeta.view, browser.view, activity.view, update.view], spacing: 8)
        let planBtn = makeButton(.planToggle)
        planBtn.toolTip = "一键切换系统级只读讨论锁（macOS chflags uchg）；解锁瞬间自动打改前快照。"
        let secretBtn = makeButton(.secretList)
        secretBtn.toolTip = "在本机 0o600 私有保险箱管理 API Key，不经过 Gemini 云端对话框，彻底绕开 DLP。"
        let resumeBtn = makeButton(.resumePrompt)
        resumeBtn.toolTip = "复制带双浏览器与任务黑板状态的续接口令（不重置计数）。"
        let harnessActions = actionRow([planBtn, secretBtn, resumeBtn])
        let connectChromeBtn = makeButton(.chromeConnect)
        connectChromeBtn.toolTip = "连接日常已登录的正式版 Google Chrome（如 Google Flow），点一次 Allow 后常驻零弹窗复用。"
        let connectBetaBtn = makeButton(.chromeBetaConnect)
        connectBetaBtn.toolTip = "连接独立运行的 Google Chrome Beta（如推特队列专用），与正式版物理隔离互不干扰。"
        let browserActions = actionRow([connectChromeBtn, connectBetaBtn, makeButton(.browserOpen)])
        let localActions = actionRow([makeButton(.doctor), makeButton(.repair), makeButton(.pause)])
        let releaseActions = actionRow([makeButton(.checkUpdates), makeButton(.update), makeButton(.rollback)])
        let help = makeButton(.connection)
        help.bezelStyle = .inline
        help.isBordered = false
        help.contentTintColor = .linkColor
        let helpRow = NSStackView(views: [help, makeButton(.connectionTest), NSView()])
        help.setContentHuggingPriority(.required, for: .horizontal)
        notice.font = .systemFont(ofSize: 12)
        statusNotice.font = .systemFont(ofSize: 12)
        for label in [notice, statusNotice] {
            label.maximumNumberOfLines = 2
            label.lineBreakMode = .byTruncatingTail
        }
        statusNotice.textColor = .systemRed
        let entryRow = actionRow([openAnyEntry, handoffEntry, makeButton(.setup)])
        let root = stack([heading, entryRow, separator(), rows, separator(), harnessActions, browserActions, localActions, releaseActions, helpRow, notice, statusNotice], spacing: 9)
        guard let content = panel.contentView else { return panel }
        root.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(root)
        NSLayoutConstraint.activate([
            root.topAnchor.constraint(equalTo: content.topAnchor, constant: 20),
            root.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 22),
            root.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -22),
            root.bottomAnchor.constraint(lessThanOrEqualTo: content.bottomAnchor, constant: -16),
        ])
        panel.initialFirstResponder = buttons[.openAnyFolder]
        render()
        return panel
    }

    private func stack(_ views: [NSView], spacing: CGFloat) -> NSStackView {
        let stack = NSStackView(views: views)
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = spacing
        for view in views { view.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true }
        return stack
    }

    private func separator() -> NSBox {
        let line = NSBox()
        line.boxType = .separator
        return line
    }

    private func actionRow(_ buttons: [NSButton]) -> NSStackView {
        let row = NSStackView(views: buttons)
        row.distribution = .fillEqually
        row.spacing = 9
        return row
    }

    private func makeButton(_ action: Action) -> NSButton {
        let button = NSButton(title: action.title, target: self, action: #selector(handleButton(_:)))
        button.identifier = .init(action.rawValue)
        button.bezelStyle = .rounded
        buttons[action] = button
        return button
    }

    @objc private func handleButton(_ sender: NSButton) {
        guard let raw = sender.identifier?.rawValue, let action = Action(rawValue: raw) else { return }
        if action == .openAnyFolder { chooseAnyFolder(); return }
        if action == .projectOpen { chooseProject(); return }
        if action == .folderAdopt { chooseFolderToAdopt(); return }
        if action == .secretList { openSecretVaultDialog(); return }
        if action == .setup { showSetup(); return }
        run(action)
    }

    @objc private func chooseAnyFolder() {
        guard inFlight == nil, !selectingProject, instructions == nil, setupSheet == nil else { return }
        let panel = revealWindow()
        let picker = NSOpenPanel()
        picker.title = "打开项目文件夹"
        picker.prompt = "打开项目"
        picker.message = "自动识别 Git 仓库（隔离工作区，不破坏原仓库）或普通文件夹（安全纳管）。"
        picker.canChooseFiles = false
        picker.canChooseDirectories = true
        picker.allowsMultipleSelection = false
        picker.canCreateDirectories = false
        selectingProject = true
        renderButtons()
        picker.beginSheetModal(for: panel) { [weak self] response in
            guard let self else { return }
            self.selectingProject = false
            self.renderButtons()
            guard response == .OK, let url = picker.url, url.isFileURL else { return }
            self.run(.inspectAnyFolder, arguments: ["--folder", url.path])
        }
    }

    @objc private func chooseProject() {
        guard inFlight == nil, !selectingProject, instructions == nil, setupSheet == nil else { return }
        let panel = revealWindow()
        let picker = NSOpenPanel()
        picker.title = "选择项目仓库"
        picker.prompt = "进入项目"
        picker.message = "基于当前已提交版本创建隔离工作区；未提交修改保留在原仓库。已有工作区会继续使用。"
        picker.canChooseFiles = false
        picker.canChooseDirectories = true
        picker.allowsMultipleSelection = false
        picker.canCreateDirectories = false
        selectingProject = true
        renderButtons()
        picker.beginSheetModal(for: panel) { [weak self] response in
            guard let self else { return }
            self.selectingProject = false
            self.renderButtons()
            guard response == .OK, let url = picker.url, url.isFileURL else { return }
            self.run(.projectOpen, arguments: ["--repo", url.path])
        }
    }

    private func run(_ action: Action, arguments: [String] = [], stdinData: Data? = nil) {
        guard inFlight == nil, !selectingProject else { return }
        inFlight = action
        if action == .status {
            if status == nil {
                menuStatus.title = "正在检查状态…"
                if statusNotice.stringValue.isEmpty {
                    statusNotice.textColor = .secondaryLabelColor
                    statusNotice.stringValue = "正在读取本机状态…"
                }
            }
        } else if action == .chromeConnect {
            setNotice("正在唤起正式版 Google Chrome，请在浏览器弹出的确认框点击一次「Allow / 允许」…")
        } else if action == .chromeBetaConnect {
            setNotice("正在唤起 Google Chrome Beta，请在浏览器弹出的确认框点击一次「Allow / 允许」…")
        } else {
            setNotice("正在\(action.title)…")
        }
        renderButtons()
        Helper.run(action, arguments: arguments, stdinData: stdinData) { [weak self] result in self?.finish(action, result: result) }
    }

    private func finish(_ action: Action, result: Result<Reply, HelperFailure>) {
        inFlight = nil
        switch result {
        case .failure(let failure):
            reportFailure(action, message: failure.rawValue)
            if action == .setup { setupWanted = false }
            if action == .connectionTest { returnToSetup = false }
        case .success(let reply):
            if let latest = reply.status {
                status = latest
                if action == .status && latest.update != nil { checkedUpdate = nil }
            }
            if action == .checkUpdates || action == .update || action == .rollback { checkedUpdate = reply.update }
            if !reply.ok {
                let message = readable(reply.message)
                reportFailure(action, message: message.isEmpty ? HelperFailure.failed.rawValue : message)
                if action == .setup { setupWanted = false }
                if action == .connectionTest { returnToSetup = false }
            } else if action == .setup {
                guard let value = reply.setup, value.schemaVersion == 1 else {
                    setupWanted = false
                    reportFailure(action, message: HelperFailure.invalid.rawValue)
                    render()
                    return
                }
                setupSummary = value
                if setupWanted {
                    if setupSheet == nil { makeSetupSheet() }
                    renderSetup(message: reply.message)
                }
            } else if action == .status {
                if reply.status == nil {
                    reportFailure(action, message: HelperFailure.invalid.rawValue)
                } else {
                    statusNotice.stringValue = ""
                    statusNotice.toolTip = nil
                }
            } else {
                let message = readable(reply.message)
                let summary = message.isEmpty ? "\(action.title)完成。" : message
                let changedVersion = action == .update || action == .rollback
                setNotice(changedVersion ? summary + " 已加载更新。" : summary)
                if action == .inspectAnyFolder {
                    guard let info = reply.folderInfo, let targetPath = info.path, !targetPath.isEmpty else {
                        reportFailure(action, message: "无法识别所选文件夹，请重试。")
                        render()
                        return
                    }
                    if info.kind == "git_slot" && info.dirty == true && info.exists != true {
                        let dirtyCount = info.dirtyCount ?? 0
                        let sampleFiles = (info.dirtyFiles ?? []).prefix(5).joined(separator: "\n• ")
                        let filesBlock = sampleFiles.isEmpty ? "" : "\n\n未提交文件示例：\n• \(sampleFiles)"
                        let alert = NSAlert()
                        alert.alertStyle = .informational
                        alert.messageText = "检测到「\(info.name ?? "项目")」有 \(dirtyCount) 处未提交改动"
                        alert.informativeText = "Pure Gemini 会基于已提交版本（HEAD）创建隔离工作区，未提交的改动会安全保留在原仓库，不会出现在新隔离工作区中。如需包含这些改动，请先 git commit 后再打开。\(filesBlock)"
                        alert.addButton(withTitle: "继续打开（基于已提交版本）")
                        alert.addButton(withTitle: "先取消，我去提交")
                        if alert.runModal() == .alertFirstButtonReturn {
                            render()
                            run(.openAnyFolder, arguments: ["--folder", targetPath])
                            return
                        } else {
                            setNotice("已取消打开，提交改动后再试即可。")
                        }
                    } else {
                        render()
                        run(.openAnyFolder, arguments: ["--folder", targetPath])
                        return
                    }
                } else if action == .projectOpen || action == .openAnyFolder {
                    guard let details = reply.details, !details.isEmpty, details.utf8.count <= 32 * 1024 else {
                        reportFailure(action, message: "工作区响应缺少接入说明，请重新检查项目状态。")
                        render()
                        return
                    }
                    NSPasteboard.general.clearContents()
                    let copied = NSPasteboard.general.setString(details, forType: .string)
                    setNotice(summary + (copied ? " 开场说明已复制，可粘贴到 Gemini。" : " 请在说明窗口手动复制。"))
                    showDetails(title: "项目已就绪 · 开场说明", details: details)
                } else if action == .compactHandoff {
                    if let details = reply.details, !details.isEmpty, details.utf8.count <= 32 * 1024 {
                        NSPasteboard.general.clearContents()
                        let copied = NSPasteboard.general.setString(details, forType: .string)
                        let msg = copied ? "\(summary) 已切换至 Gemini，按 Cmd+N 后 Cmd+V 粘贴继续。" : summary
                        setNotice(msg)
                        if copied {
                            postBannerNotification(
                                title: "Pure Gemini · 无损换窗已就绪",
                                body: "已打快照并复制交接口令，请在 Gemini 按 Cmd+N → Cmd+V 粘贴继续。"
                            )
                        }
                        if let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.google.GeminiMacOS") {
                            NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration(), completionHandler: nil)
                        } else if window?.isVisible == true {
                            showDetails(title: "无损换窗交接口令", details: details)
                        }
                    }
                } else if action == .shareFile {
                    if let details = reply.details, !details.isEmpty, details.utf8.count <= 32 * 1024 {
                        NSPasteboard.general.clearContents()
                        let copied = NSPasteboard.general.setString(details, forType: .string)
                        setNotice(copied ? "\(summary) 路径说明已复制到剪贴板。" : summary)
                        if copied {
                            postBannerNotification(title: "Pure Gemini · 文件已临时共享", body: summary)
                        }
                        if window?.isVisible == true {
                            showDetails(title: "已临时共享给 Gemini", details: details)
                        }
                    }
                } else if action == .geminiReconnect || action == .geminiAutoHealToggle || action == .clearShared || action == .relayToggle || action == .relayAddDir || action == .relayRemoveDir {
                    if window?.isVisible != true {
                        postBannerNotification(title: "Pure Gemini", body: summary)
                    }
                } else if action == .resumePrompt || action == .folderAdopt {
                    if let details = reply.details, !details.isEmpty, details.utf8.count <= 32 * 1024 {
                        NSPasteboard.general.clearContents()
                        let copied = NSPasteboard.general.setString(details, forType: .string)
                        let label = action == .folderAdopt ? "纳管目录说明" : "新窗无损续接口令"
                        setNotice(copied ? "\(summary) 口令已复制到剪贴板。" : summary)
                        showDetails(title: label, details: details)
                    }
                } else if action == .connectionTest, let details = reply.details, !details.isEmpty {
                    showDetails(title: action.title, details: details)
                } else if action == .connection || action == .doctor || action == .secretList {
                    let details = readable(reply.details, limit: 6000, multiline: true)
                    if !details.isEmpty { showDetails(title: action.title, details: details) }
                }
            }
        }
        render()
        if action == .status, !offeredSetup, window?.isVisible == true,
           instructions == nil, !selectingProject {
            offeredSetup = true
            if ["not-installed", "legacy"].contains(status?.installation?.state ?? "")
                || ["not-verified", "client-observed"].contains(status?.connection?.state ?? "") {
                showSetup()
                return
            }
        }
        if setupWanted, setupSheet == nil, instructions == nil, action != .setup {
            run(.setup)
        } else if action != .status && action != .setup {
            refreshVisibleWindow()
        }
    }

    private func reportFailure(_ action: Action, message: String) {
        if action == .status {
            status = nil
            checkedUpdate = nil
            statusNotice.textColor = .systemRed
            statusNotice.stringValue = message
            statusNotice.toolTip = message
        } else {
            setNotice(message, error: true)
        }
    }

    private func postBannerNotification(title: String, body: String) {
        DispatchQueue.global(qos: .utility).async {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            proc.arguments = [
                "-e",
                "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                title,
                body,
            ]
            proc.standardOutput = Pipe()
            proc.standardError = Pipe()
            try? proc.run()
        }
    }

    private func setNotice(_ text: String, error: Bool = false) {
        notice.stringValue = text
        notice.toolTip = text
        notice.textColor = error ? .systemRed : .secondaryLabelColor
        if setupSheet != nil {
            setupNotice.stringValue = text
            setupNotice.toolTip = text
            setupNotice.textColor = error ? .systemRed : .secondaryLabelColor
        }
    }

    private func render() {
        let reportedVersion = readable(status?.version, limit: 48)
        let bundleVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String
        let managed = status?.installation?.state == "installed"
        let versionNumber = managed && !reportedVersion.isEmpty ? reportedVersion : (bundleVersion ?? reportedVersion)
        version.stringValue = versionNumber.isEmpty ? "" : "\(managed ? "当前" : "套件") \(versionNumber)"
        let states = status?.installation?.state == "legacy" ? Presentation.legacyService : Presentation.service
        service.set(status?.service, using: states, version: true)
        planModeRow.set(status?.planMode, using: Presentation.planMode)
        gemini.set(status?.gemini, using: Presentation.gemini, version: true)
        connection.set(status?.connection, using: Presentation.connection)
        userChrome.set(status?.userChrome, using: Presentation.userBrowser, version: true)
        userChromeBeta.set(status?.userChromeBeta, using: Presentation.userBrowser, version: true)
        browser.set(status?.browser, using: Presentation.browser)
        update.set(checkedUpdate ?? status?.update, using: Presentation.update, version: true)
        if let value = status?.activity, value.unknown != true, let count = value.activeCount, count >= 0, let busy = value.busy {
            let detail = busy && count == 0 ? "维护或恢复处理中" : ""
            activity.set(.init("\(count) 项", busy ? .controlAccentColor : .secondaryLabelColor), detail: detail)
        } else {
            activity.set(.unknown)
        }
        let isPlanLocked = status?.planMode?.state == "locked"
        let ghState = status?.geminiHealth?.state ?? ""
        let fatiguedProject = (status?.projects ?? []).first { $0.isArchived != true && $0.sessionFatigue?.recommended == true }
        let connState = status?.connection?.state ?? ""
        let isVerified = managed && (connState == "roundtrip-passed" || connState == "native-roundtrip-passed")
        onboardingMenuItem?.isHidden = isVerified

        planSubmenuItem?.title = isPlanLocked ? "🔒 只读讨论锁（已锁定 · 点此解锁）" : "🔓 只读讨论锁（防 AI 改文件）"
        handoffSubmenuItem?.title = fatiguedProject != nil
            ? "🟡 换新对话继续（建议：\(fatiguedProject!.name)）"
            : "✨ 换新对话继续（防卡顿）"
        geminiHealthSubmenuItem?.title = ghState == "wedged"
            ? "⚠️ Gemini 卡死修复（长连接僵死 · 点此重启）"
            : (ghState == "lagging" ? "🟡 Gemini 卡死修复（老对话较卡）" : "🩺 Gemini 卡死修复")
        let rrOn = status?.readRelay?.enabled == true
        let rrCount = status?.readRelay?.allowCount ?? 0
        relaySubmenuItem?.title = rrOn
            ? "📎 临时共享与白名单中转（已开 · \(rrCount) 目录）"
            : "📎 临时共享与白名单中转"
        toolsDrawerItem?.title = isPlanLocked
            ? "🛠️ 工具与安全（🔒 只读中）"
            : (ghState == "wedged" ? "🛠️ 工具与安全（⚠️ Gemini卡死）" : "🛠️ 工具与安全")
        buttons[.planToggle]?.title = isPlanLocked ? "🔓 解锁执行" : "🔒 只读锁"

        if let state = status?.service?.state, let presentation = states[state] {
            var tags: [String] = []
            if ghState == "wedged" { tags.append("⚠️ Gemini卡死") }
            else if let fp = fatiguedProject { tags.append("🟡 建议换窗(\(fp.name))") }
            else { tags.append("Gemini 正常") }
            if isPlanLocked { tags.append("🔒 只读中") }
            if status?.userChrome?.state == "ready" { tags.append("Chrome") }
            if status?.userChromeBeta?.state == "ready" { tags.append("Beta") }
            let dot = state == "running" ? "●" : "○"
            menuStatus.title = "\(dot) \(presentation.label) · " + tags.joined(separator: " · ")
        } else if !statusNotice.stringValue.isEmpty {
            menuStatus.title = "○ 无法读取服务状态"
        } else {
            menuStatus.title = "○ 服务状态未知"
        }
        rebuildProjectSubmenus()
        renderButtons()
    }

    private func renderButtons() {
        let idle = inFlight == nil && !selectingProject
        let serviceState = status?.service?.state
        let installation = status?.installation?.state
        let installed = installation == "installed" || (installation == nil && (serviceState == "running" || serviceState == "stopped"))
        let canInstall = installation == "legacy" || installation == "not-installed" || (installation == nil && serviceState == "not-installed")
        let repair = canInstall ? Action.install : Action.repair
        let pause = serviceState == "stopped" ? Action.resume : Action.pause
        buttons[.repair]?.title = repair.title
        buttons[.repair]?.identifier = .init(repair.rawValue)
        buttons[.pause]?.title = pause.title
        buttons[.pause]?.identifier = .init(pause.rawValue)
        buttons[.doctor]?.isEnabled = idle
        buttons[.connection]?.isEnabled = idle
        buttons[.connectionTest]?.isEnabled = idle
        buttons[.openAnyFolder]?.isEnabled = idle && instructions == nil && setupSheet == nil
        openAnyFolderMenuItem?.isEnabled = idle && instructions == nil && setupSheet == nil
        buttons[.compactHandoff]?.isEnabled = idle && instructions == nil && setupSheet == nil
        buttons[.projectOpen]?.isEnabled = idle && serviceState == "running" && instructions == nil && setupSheet == nil
        projectMenuItem?.isEnabled = idle && serviceState == "running" && instructions == nil && setupSheet == nil
        buttons[.folderAdopt]?.isEnabled = idle && instructions == nil && setupSheet == nil
        adoptFolderMenuItem?.isEnabled = idle && instructions == nil && setupSheet == nil
        buttons[.planToggle]?.isEnabled = idle && instructions == nil && setupSheet == nil
        planToggleMenuItem?.isEnabled = idle && instructions == nil && setupSheet == nil
        buttons[.secretList]?.isEnabled = idle && instructions == nil && setupSheet == nil
        secretVaultMenuItem?.isEnabled = idle && instructions == nil && setupSheet == nil
        buttons[.setup]?.isEnabled = idle && instructions == nil
        onboardingMenuItem?.isEnabled = idle && instructions == nil
        setupMenuItem?.isEnabled = idle && instructions == nil
        buttons[.chromeConnect]?.isEnabled = idle && instructions == nil && setupSheet == nil
        connectChromeMenuItem?.isEnabled = idle && instructions == nil && setupSheet == nil
        buttons[.chromeBetaConnect]?.isEnabled = idle && instructions == nil && setupSheet == nil
        connectBetaMenuItem?.isEnabled = idle && instructions == nil && setupSheet == nil
        buttons[.resumePrompt]?.isEnabled = idle && instructions == nil && setupSheet == nil
        resumePromptMenuItem?.isEnabled = idle && instructions == nil && setupSheet == nil
        let browserReady = idle && ["ready", "not-started"].contains(status?.browser?.state ?? "")
        buttons[.browserOpen]?.isEnabled = browserReady
        browserOpenMenuItem?.isEnabled = browserReady
        checkUpdatesMenuItem?.isEnabled = idle
        buttons[.repair]?.isEnabled = idle
        buttons[.pause]?.isEnabled = idle && (serviceState == "running" || (installed && serviceState == "stopped"))
        buttons[.checkUpdates]?.isEnabled = idle
        buttons[.update]?.isEnabled = idle && (checkedUpdate ?? status?.update)?.state == "available"
        buttons[.rollback]?.isEnabled = idle && installed
        for (name, button) in setupControls {
            button.isEnabled = name == "close" || idle
        }
        setupControls["probe"]?.isEnabled = idle && setupSummary?.canProbe == true
        setupControls["local"]?.isEnabled = idle && setupSummary?.local.action != nil
        setupControls["gemini"]?.isEnabled = idle && setupSummary?.gemini.state == "installed"
    }

    @objc private func showSetup() {
        guard !selectingProject, instructions == nil else { return }
        _ = revealWindow()
        setupWanted = true
        if inFlight == nil { run(.setup) }
    }

    private func makeSetupSheet() {
        guard let window, window.isVisible, instructions == nil, setupSheet == nil else { return }
        let sheet = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 480, height: 548), styleMask: [.titled], backing: .buffered, defer: false)
        sheet.title = "完成首次设置"
        let title = NSTextField(labelWithString: "连接 Gemini，开始使用")
        title.font = .systemFont(ofSize: 18, weight: .semibold)
        let explanation = NSTextField(wrappingLabelWithString: "自动检查本地环境；账号、目录和系统授权由你在对应应用中确认。")
        explanation.font = .systemFont(ofSize: 12)
        explanation.textColor = .secondaryLabelColor
        setupLabels = (0..<3).map { _ in
            let label = NSTextField(wrappingLabelWithString: "正在检查…")
            label.font = .systemFont(ofSize: 12)
            label.maximumNumberOfLines = 5
            return label
        }
        setupControls = [:]
        func button(_ name: String, _ title: String, _ selector: Selector) -> NSButton {
            let control = NSButton(title: title, target: self, action: selector)
            control.bezelStyle = .rounded
            control.identifier = .init("setup-" + name)
            setupControls[name] = control
            return control
        }
        let local = button("local", "准备本地环境", #selector(prepareSetupLocal))
        let open = button("gemini", "打开 Gemini", #selector(openSetupGemini))
        let copy = button("path", "复制工作目录路径", #selector(copySetupPath))
        let probe = button("probe", "生成自检说明", #selector(beginSetupProbe))
        let refresh = button("refresh", "重新检测", #selector(refreshSetup))
        let help = button("help", "浏览器与系统权限说明", #selector(showSetupHelp))
        help.bezelStyle = .inline
        help.isBordered = false
        help.contentTintColor = .linkColor
        let close = button("close", "关闭", #selector(closeSetup))
        close.keyEquivalent = "\u{1b}"
        setupNotice.font = .systemFont(ofSize: 12)
        setupNotice.maximumNumberOfLines = 3
        let scope = NSTextField(wrappingLabelWithString: "自检确认本地通道往返，不代表所有功能或网站都已授权。新会话请确认连接目录；换账号或撤销授权后请重新自检。")
        scope.font = .systemFont(ofSize: 11)
        scope.textColor = .secondaryLabelColor
        let root = stack([title, explanation, separator(), setupLabels[0], local,
                          separator(), setupLabels[1], actionRow([open, copy]),
                          separator(), setupLabels[2], actionRow([probe, refresh]),
                          scope, setupNotice, help, NSStackView(views: [NSView(), close])], spacing: 10)
        guard let content = sheet.contentView else { return }
        root.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(root)
        NSLayoutConstraint.activate([
            root.topAnchor.constraint(equalTo: content.topAnchor, constant: 18),
            root.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 20),
            root.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -20),
            root.bottomAnchor.constraint(lessThanOrEqualTo: content.bottomAnchor, constant: -16),
        ])
        setupSheet = sheet
        window.beginSheet(sheet)
    }

    private func renderSetup(message: String) {
        guard let summary = setupSummary, setupLabels.count == 3 else { return }
        for (index, step) in [summary.local, summary.gemini, summary.connection].enumerated() {
            let text = "\(index + 1). \(readable(step.title, limit: 120))\n\(readable(step.detail, limit: 1600, multiline: true))"
            setupLabels[index].stringValue = text
            setupLabels[index].toolTip = text
        }
        let localAction = summary.local.action.flatMap(Action.init(rawValue:))
        setupControls["local"]?.title = localAction?.title ?? "本地环境已就绪"
        setupControls["local"]?.isHidden = summary.local.state == "ready"
        let previous = summary.connection.state != "not-verified" && summary.connection.state != "client-observed"
        setupControls["probe"]?.title = previous ? "重新生成自检说明" : "生成自检说明"
        setupNotice.stringValue = readable(message, limit: 1000, multiline: true)
        setupNotice.toolTip = message
        setupNotice.textColor = .secondaryLabelColor
        renderButtons()
    }

    @objc private func prepareSetupLocal() {
        guard let raw = setupSummary?.local.action, let action = Action(rawValue: raw),
              [.install, .repair, .resume, .doctor].contains(action) else { return }
        if action == .doctor {
            closeSetup()
            returnToSetup = true
        }
        run(action)
    }

    @objc private func refreshSetup() { run(.setup) }

    @objc private func copySetupPath() {
        guard let path = setupSummary?.workspacePath, !path.isEmpty, path.utf8.count <= 4096 else { return }
        NSPasteboard.general.clearContents()
        if NSPasteboard.general.setString(path, forType: .string) {
            setupNotice.stringValue = "路径已复制。在 Gemini Tasks 的 Connected Folders 中添加这个目录。"
        }
    }

    @objc private func openSetupGemini() {
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.google.GeminiMacOS") else {
            setupNotice.stringValue = "未找到 Gemini。请从 Google 官方网站安装后重新检测。"
            return
        }
        NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration()) { [weak self] _, error in
            DispatchQueue.main.async {
                if error != nil { self?.setupNotice.stringValue = "无法打开 Gemini，请手动打开后连接工作目录。" }
            }
        }
    }

    @objc private func beginSetupProbe() {
        guard inFlight == nil, setupSummary?.canProbe == true else { return }
        closeSetup()
        returnToSetup = true
        run(.connectionTest)
    }

    @objc private func showSetupHelp() {
        guard inFlight == nil, let help = setupSummary?.optionalHelp, !help.isEmpty else { return }
        closeSetup()
        returnToSetup = true
        showDetails(title: "浏览器与系统权限", details: help)
    }

    @objc private func closeSetup() {
        setupWanted = false
        if let sheet = setupSheet { window?.endSheet(sheet) }
        setupSheet = nil
        setupControls = [:]
        setupLabels = []
        renderButtons()
    }

    private func showDetails(title: String, details: String) {
        guard let window, window.isVisible, instructions == nil else { return }
        instructionText = details
        let sheet = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 426, height: 294), styleMask: [.titled], backing: .buffered, defer: false)
        sheet.title = title
        let scroll = NSTextView.scrollableTextView()
        guard let text = scroll.documentView as? NSTextView else { return }
        text.string = details
        text.font = .systemFont(ofSize: 13)
        text.isEditable = false
        text.isSelectable = true
        text.textContainerInset = NSSize(width: 9, height: 8)
        scroll.borderType = .bezelBorder
        scroll.hasVerticalScroller = true
        let copy = NSButton(title: "复制说明", target: self, action: #selector(copyInstructions))
        let close = NSButton(title: returnToSetup ? "返回设置" : "完成", target: self, action: #selector(closeInstructions))
        close.keyEquivalent = "\r"
        let actions = NSStackView(views: [NSView(), copy, close])
        let root = stack([scroll, actions], spacing: 12)
        guard let content = sheet.contentView else { return }
        root.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(root)
        NSLayoutConstraint.activate([
            root.topAnchor.constraint(equalTo: content.topAnchor, constant: 16),
            root.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 16),
            root.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -16),
            root.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -16),
        ])
        instructions = sheet
        window.beginSheet(sheet)
    }

    @objc private func copyInstructions() {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(instructionText, forType: .string)
    }

    @objc private func closeInstructions() {
        guard let sheet = instructions else { return }
        window?.endSheet(sheet)
        instructions = nil
        instructionText = ""
        renderButtons()
        if returnToSetup {
            returnToSetup = false
            showSetup()
        }
    }
}

let application = NSApplication.shared
private let companion = Companion()
application.setActivationPolicy(.accessory)
application.delegate = companion
application.run()
