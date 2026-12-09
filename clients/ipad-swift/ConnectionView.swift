import Foundation
import SwiftUI
import UIKit

private let panelBackground = Color(red: 0.949, green: 0.957, blue: 0.933)
private let darkGreen = Color(red: 0.09, green: 0.20, blue: 0.16)
private let textMuted = Color(red: 0.31, green: 0.40, blue: 0.35)
private let quietBorder = Color(red: 0.79, green: 0.84, blue: 0.79)
private let accent = Color(red: 0.83, green: 0.92, blue: 0.51)

@MainActor
struct ConnectionView: View {
    @StateObject private var browser = DashboardBrowser()
    @AppStorage("refind.rememberedServerOrigin") private var rememberedAddress = ""
    @Environment(\.openURL) private var openURL
    @Environment(\.scenePhase) private var scenePhase
    @FocusState private var addressFocused: Bool
    @State private var enteredAddress = ""
    @State private var validationError: String?
    @State private var showingEditor = false
    @State private var attemptedRestore = false

    var body: some View {
        Group {
            if browser.phase == .idle {
                welcome
            } else {
                connectedLayout
            }
        }
        .foregroundStyle(darkGreen)
        .background(panelBackground.ignoresSafeArea())
        .onChange(of: browser.confirmedAddress) { _, newAddress in
            if let newAddress { rememberedAddress = newAddress }
        }
        .task { restoreServer() }
        .onChange(of: scenePhase) { _, phase in
            if phase == .background { browser.suspendBluetooth() }
        }
    }

    private var welcome: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                brandMark(size: 53)
                VStack(alignment: .leading, spacing: 8) {
                    Text("连接 ReFind")
                        .font(.largeTitle.bold())
                        .accessibilityAddTraits(.isHeader)
                    Text("在电脑上启动 ReFind，并从终端复制 iPad 连接链接。")
                        .foregroundStyle(textMuted)
                        .fixedSize(horizontal: false, vertical: true)
                }
                addressEditor
            }
            .padding(28)
            .frame(maxWidth: 560)
            .frame(maxWidth: .infinity)
            .padding(.vertical, 38)
        }
        .scrollDismissesKeyboard(.interactively)
    }

    private var connectedLayout: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                brandMark(size: 34)
                VStack(alignment: .leading, spacing: 2) {
                    Text("ReFind")
                        .font(.headline)
                    if let address = browser.currentAddress {
                        Text(address)
                            .font(.caption.monospaced())
                            .lineLimit(1)
                            .truncationMode(.middle)
                            .foregroundStyle(textMuted)
                    }
                }
                .accessibilityElement(children: .combine)
                Spacer(minLength: 8)
                Button(action: toggleEditor) {
                    Label(showingEditor ? "关闭设置" : "更换服务器", systemImage: showingEditor ? "xmark" : "gearshape")
                }
                .buttonStyle(TabletButtonStyle(primary: false))
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 5)

            Divider()
            if showingEditor {
                addressEditor
                    .frame(maxWidth: 580)
                    .frame(maxWidth: .infinity)
                    .padding(.horizontal, 17)
                    .padding(.vertical, 12)
                Divider()
            }

            ZStack {
                DashboardWebView(browser: browser)
                    .opacity(browser.phase == .ready ? 1 : 0)
                    .allowsHitTesting(browser.phase == .ready)
                    .accessibilityHidden(browser.phase != .ready)
                switch browser.phase {
                case .loading:
                    ProgressView("正在连接电脑上的 ReFind…")
                        .tint(darkGreen)
                        .padding()
                case .failed(let problem):
                    errorPanel(problem)
                case .ready, .idle:
                    EmptyView()
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private var addressEditor: some View {
        VStack(alignment: .leading, spacing: 9) {
            Text("电脑地址")
                .font(.subheadline.weight(.semibold))
                .accessibilityHidden(true)

            HStack(spacing: 9) {
                TextField("192.168.1.20:8765", text: $enteredAddress)
                    .keyboardType(.URL)
                    .textContentType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .submitLabel(.go)
                    .focused($addressFocused)
                    .onSubmit(connect)
                    .padding(.horizontal, 13)
                    .frame(minHeight: 48)
                    .background(Color.white, in: RoundedRectangle(cornerRadius: 10))
                    .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(quietBorder))
                    .accessibilityLabel("电脑地址或 iPad 配对链接")

                PasteButton(payloadType: String.self) { values in
                    guard let value = values.first else { return }
                    enteredAddress = value
                    validationError = nil
                }
                .tint(darkGreen)
                .frame(minWidth: 44, minHeight: 48)
                .accessibilityLabel("粘贴连接地址")
            }

            if let validationError {
                Text(validationError)
                    .font(.footnote)
                    .foregroundStyle(Color(red: 0.65, green: 0.19, blue: 0.15))
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                Text("可以粘贴完整配对链接，也可以输入电脑的 IP 和端口。")
                    .font(.footnote)
                    .foregroundStyle(textMuted)
            }

            Button(action: connect) {
                Label("连接", systemImage: "arrow.right")
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(TabletButtonStyle(primary: true))
            .disabled(enteredAddress.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
        }
        .padding(15)
        .background(Color.white.opacity(0.58), in: RoundedRectangle(cornerRadius: 13))
        .overlay(RoundedRectangle(cornerRadius: 13).strokeBorder(quietBorder))
    }

    private func errorPanel(_ problem: DashboardProblem) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 13) {
                Image(systemName: "wifi.exclamationmark")
                    .font(.system(size: 26, weight: .semibold))
                    .accessibilityHidden(true)
                Text("连接未完成")
                    .font(.title2.bold())
                    .accessibilityAddTraits(.isHeader)
                Text(problem.message)
                    .foregroundStyle(textMuted)

                if problem.suggestsNetworkSettings {
                    Text("如曾拒绝本地网络访问，可前往「设置 → 隐私与安全性 → 本地网络」为 ReFind 开启访问。")
                        .font(.footnote)
                        .foregroundStyle(textMuted)
                }

                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 9) { problemActions(problem) }
                    VStack(alignment: .leading, spacing: 9) { problemActions(problem) }
                }
            }
            .frame(maxWidth: 500, alignment: .leading)
            .frame(maxWidth: .infinity)
            .padding(24)
        }
        .defaultScrollAnchor(.center)
    }

    @ViewBuilder
    private func problemActions(_ problem: DashboardProblem) -> some View {
        Button("重试连接", action: browser.retry)
            .buttonStyle(TabletButtonStyle(primary: true))
        if problem.suggestsNetworkSettings {
            Button("打开设置") {
                if let settings = URL(string: UIApplication.openSettingsURLString) {
                    openURL(settings)
                }
            }
            .buttonStyle(TabletButtonStyle(primary: false))
        }
    }

    private func brandMark(size: CGFloat) -> some View {
        Image(systemName: "scope")
            .font(.system(size: size * 0.53, weight: .medium))
            .frame(width: size, height: size)
            .foregroundStyle(accent)
            .background(darkGreen, in: RoundedRectangle(cornerRadius: size * 0.24))
            .accessibilityHidden(true)
    }

    private func toggleEditor() {
        showingEditor.toggle()
        if showingEditor {
            enteredAddress = browser.currentAddress ?? ""
            validationError = nil
        } else {
            enteredAddress = ""
            addressFocused = false
        }
    }

    private func connect() {
        do {
            let address = try ServerAddress.parse(enteredAddress)
            enteredAddress = ""
            validationError = nil
            addressFocused = false
            showingEditor = false
            browser.connect(address)
        } catch {
            validationError = error.localizedDescription
        }
    }

    private func restoreServer() {
        guard !attemptedRestore else { return }
        attemptedRestore = true
        guard !rememberedAddress.isEmpty else { return }
        do {
            let address = try ServerAddress.parse(rememberedAddress)
            browser.connect(address)
        } catch {
            rememberedAddress = ""
        }
    }
}

private struct TabletButtonStyle: ButtonStyle {
    var primary: Bool
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.subheadline.weight(.semibold))
            .foregroundStyle(darkGreen)
            .padding(.horizontal, 13)
            .frame(minHeight: 44)
            .background(primary ? accent : Color.white.opacity(0.66), in: RoundedRectangle(cornerRadius: 9))
            .overlay(RoundedRectangle(cornerRadius: 9).strokeBorder(primary ? Color.clear : quietBorder))
            .opacity(isEnabled ? (configuration.isPressed ? 0.73 : 1) : 0.50)
    }
}
