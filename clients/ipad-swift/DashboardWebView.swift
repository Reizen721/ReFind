import Foundation
import SwiftUI
import UIKit
import WebKit

struct DashboardProblem: Equatable {
    let message: String
    let suggestsNetworkSettings: Bool

    static let wrongPage = DashboardProblem(
        message: "这个地址没有提供 ReFind 的 iPad 页面。请在电脑上更新并启动 ReFind，再复制终端打印的 iPad 链接。",
        suggestsNetworkSettings: false
    )

    static let timedOut = DashboardProblem(
        message: "连接超时。请确认电脑和 iPad 在同一个局域网，电脑上的 ReFind 仍在运行，并核对 IP 地址和端口。",
        suggestsNetworkSettings: true
    )

    static func from(_ error: Error) -> DashboardProblem {
        let error = error as NSError
        if error.domain == NSURLErrorDomain {
            switch error.code {
            case NSURLErrorTimedOut:
                return .timedOut
            case NSURLErrorNotConnectedToInternet, NSURLErrorNetworkConnectionLost, NSURLErrorDataNotAllowed,
                 NSURLErrorCannotFindHost, NSURLErrorCannotConnectToHost, NSURLErrorDNSLookupFailed:
                return DashboardProblem(
                    message: "无法连接电脑上的 ReFind。请确认电脑和 iPad 在同一个局域网，再检查电脑的 IP、端口和防火墙。",
                    suggestsNetworkSettings: true
                )
            case NSURLErrorAppTransportSecurityRequiresSecureConnection:
                return DashboardProblem(
                    message: "iPad 拒绝了这个连接地址。请复制 ReFind 终端打印的局域网 iPad 链接。",
                    suggestsNetworkSettings: false
                )
            case NSURLErrorServerCertificateUntrusted, NSURLErrorServerCertificateHasBadDate,
                 NSURLErrorSecureConnectionFailed:
                return DashboardProblem(
                    message: "这个地址的 HTTPS 连接无法验证。请检查电脑提供的 ReFind 链接。",
                    suggestsNetworkSettings: false
                )
            default:
                break
            }
        }
        return DashboardProblem(message: "页面加载失败，请重试连接。", suggestsNetworkSettings: false)
    }
}

@MainActor
private final class BLEMessageProxy: NSObject, WKScriptMessageHandler {
    weak var owner: DashboardBrowser?

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        owner?.receiveBLEMessage(message)
    }
}

@MainActor
final class DashboardBrowser: NSObject, ObservableObject, WKNavigationDelegate, WKUIDelegate {
    enum Phase: Equatable {
        case idle
        case loading
        case ready
        case failed(DashboardProblem)
    }

    @Published private(set) var phase: Phase = .idle
    @Published private(set) var confirmedAddress: String?
    let webView: WKWebView

    private(set) var currentAddress: String?
    private var permittedServer: ServerAddress?
    private var activeNavigation: WKNavigation?
    private var timeoutTask: Task<Void, Never>?
    private var attempt = UUID()
    private let bluetooth = QT2595Bluetooth()
    private let bleProxy = BLEMessageProxy()

    override init() {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .default()
        configuration.defaultWebpagePreferences.preferredContentMode = .desktop
        webView = WKWebView(frame: .zero, configuration: configuration)
        super.init()
        bleProxy.owner = self
        webView.configuration.userContentController.add(bleProxy, name: "refindBLE")
        bluetooth.onEvent = { [weak self] event in self?.sendBLEEvent(event) }
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsLinkPreview = false
        webView.allowsBackForwardNavigationGestures = false
        webView.isOpaque = false
        webView.backgroundColor = UIColor(red: 0.949, green: 0.957, blue: 0.933, alpha: 1)
    }

    func connect(_ incoming: ServerAddress) {
        // Keep only the reusable origin. The first request may carry the pairing fragment.
        let cleanServer: ServerAddress
        do {
            cleanServer = try ServerAddress.parse(incoming.rememberedAddress)
        } catch {
            fail(.wrongPage)
            return
        }

        currentAddress = cleanServer.rememberedAddress
        permittedServer = cleanServer
        beginNavigation(to: incoming.dashboard)
    }

    func retry() {
        guard let permittedServer else { return }
        beginNavigation(to: permittedServer.dashboard)
    }

    private func beginNavigation(to url: URL) {
        bluetooth.stopAndDisconnect(id: nil)
        attempt = UUID()
        let id = attempt
        timeoutTask?.cancel()
        activeNavigation = nil
        webView.stopLoading()
        phase = .loading
        activeNavigation = webView.load(URLRequest(
            url: url,
            cachePolicy: .reloadIgnoringLocalCacheData,
            timeoutInterval: 18
        ))
        if activeNavigation == nil {
            fail(.wrongPage)
            return
        }

        timeoutTask = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(18)) }
            catch { return }
            guard let self, self.attempt == id, self.phase == .loading else { return }
            self.fail(.timedOut)
        }
    }

    private func allowsDashboard(_ url: URL) -> Bool {
        guard let permittedServer, permittedServer.permits(url),
              let components = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return false }
        return components.percentEncodedPath == "/control"
    }

    func suspendBluetooth() { bluetooth.enterBackground() }

    fileprivate func receiveBLEMessage(_ message: WKScriptMessage) {
        // A message handler is visible to subframes too. Check the originating
        // frame and the currently configured page for every operation.
        guard message.webView === webView, message.frameInfo.isMainFrame,
              let senderURL = message.frameInfo.request.url, allowsDashboard(senderURL),
              let currentURL = webView.url, allowsDashboard(currentURL),
              let body = message.body as? [String: Any] else { return }
        let id: Any
        if let value = body["id"] as? String, !value.isEmpty, value.utf8.count <= 96 { id = value }
        else if let value = body["id"] as? NSNumber, value.doubleValue.isFinite { id = value }
        else { return }
        guard Set(body.keys).isSubset(of: ["id", "action", "command"]),
              let action = body["action"] as? String,
              ["connect", "disconnect", "command", "state"].contains(action),
              body["command"] == nil || body["command"] is String else {
            sendBLEEvent(["id": id, "kind": "reply", "ok": false, "connected": false,
                          "error": "蓝牙消息格式不合法。", "state": [:]])
            return
        }
        bluetooth.handle(id: id, action: action, command: body["command"] as? String)
    }

    private func sendBLEEvent(_ event: [String: Any]) {
        guard let url = webView.url, allowsDashboard(url),
              let data = try? JSONSerialization.data(withJSONObject: event, options: [.sortedKeys]),
              let encoded = String(data: data, encoding: .utf8) else { return }
        // JSONSerialization escapes all values; no raw command or error text is
        // inserted into executable JavaScript.
        webView.evaluateJavaScript("window.dispatchEvent(new CustomEvent('refind-ble',{detail:" + encoded + "}));", completionHandler: nil)
    }

    private func fail(_ problem: DashboardProblem) {
        bluetooth.stopAndDisconnect(id: nil)
        timeoutTask?.cancel()
        timeoutTask = nil
        attempt = UUID()
        activeNavigation = nil
        phase = .failed(problem)
        webView.stopLoading()
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard navigationAction.targetFrame?.isMainFrame == true,
              let url = navigationAction.request.url,
              !navigationAction.shouldPerformDownload,
              allowsDashboard(url) else {
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        guard navigationResponse.isForMainFrame,
              let response = navigationResponse.response as? HTTPURLResponse,
              let url = response.url,
              allowsDashboard(url) else {
            decisionHandler(.cancel)
            if phase == .loading { fail(.wrongPage) }
            return
        }

        guard (200..<300).contains(response.statusCode) else {
            decisionHandler(.cancel)
            let message = response.statusCode == 404
                ? DashboardProblem.wrongPage.message
                : "电脑上的 ReFind 返回了 HTTP \(response.statusCode)。请检查电脑终端后重试。"
            fail(DashboardProblem(message: message, suggestsNetworkSettings: false))
            return
        }

        guard navigationResponse.canShowMIMEType, response.mimeType == "text/html" else {
            decisionHandler(.cancel)
            fail(.wrongPage)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard let navigation, navigation === activeNavigation, phase == .loading else { return }
        let id = attempt
        // The health of the robot is shown by the web dashboard. Here we verify the HTML entry.
        let script = "Boolean(document.querySelector('meta[name=\"refind-control\"][content=\"2\"]'))"
        webView.evaluateJavaScript(script) { [weak self] value, _ in
            guard let self, self.attempt == id else { return }
            guard value as? Bool == true else {
                self.fail(.wrongPage)
                return
            }
            self.timeoutTask?.cancel()
            self.timeoutTask = nil
            self.activeNavigation = nil
            self.confirmedAddress = self.currentAddress
            self.phase = .ready
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        handleFailure(navigation, error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        handleFailure(navigation, error)
    }

    private func handleFailure(_ navigation: WKNavigation?, _ error: Error) {
        guard let navigation, navigation === activeNavigation, phase == .loading else { return }
        fail(.from(error))
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        guard phase == .loading || phase == .ready else { return }
        fail(DashboardProblem(
            message: "iPad 已停止网页进程。重新连接可以继续使用已配对的服务器。",
            suggestsNetworkSettings: false
        ))
    }

    func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        // The tablet UI keeps camera and evidence previews in its own dashboard.
        nil
    }
}

@MainActor
struct DashboardWebView: UIViewRepresentable {
    let browser: DashboardBrowser

    func makeUIView(context: Context) -> WKWebView {
        browser.webView
    }

    func updateUIView(_ uiView: WKWebView, context: Context) {}
}
