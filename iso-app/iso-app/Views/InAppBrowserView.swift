//
//  InAppBrowserView.swift
//  iso-app
//
//  A lightweight multi-tab in-app browser. Each tab is its own WKWebView backed
//  by a persistent website data store, so logins (WSJ, Substack, X, …) stick
//  across launches and tabs. Tapping Save captures the fully-rendered HTML the
//  *user* sees, paywall included. Only the extracted HTML leaves the device.
//
//  Two modes:
//   • InAppBrowserView()               → Flow A: tabbed browser (Browse tab), tabs persist.
//   • InAppBrowserView(openURL:)       → Flow B: single ephemeral tab on one URL.
//     Opening a page never analyzes it — that's the AI button's job, so reading
//     a library document's source doesn't burn a re-analysis.
//

import SwiftUI
import WebKit
import UIKit

// MARK: - Web view with an "Ask iCognition" selection action

/// A WKWebView that reports the current text selection back to SwiftUI and adds
/// an "Ask iCognition" item to the text-selection edit menu. Highlighting a
/// passage and tapping it opens the AI panel with that passage as the question.
final class AIWebView: WKWebView {
    /// Latest non-empty selection, kept up to date by the injected script.
    var selectedText = ""
    /// Called with the selection when the user picks the AI action.
    var onAskAI: ((String) -> Void)?

    override func buildMenu(with builder: UIMenuBuilder) {
        super.buildMenu(with: builder)
        guard !selectedText.isEmpty else { return }
        let action = UIAction(title: "Ask iCognition", image: UIImage(systemName: "sparkles")) { [weak self] _ in
            guard let self, !self.selectedText.isEmpty else { return }
            self.onAskAI?(self.selectedText)
        }
        builder.insertChild(UIMenu(title: "", options: .displayInline, children: [action]), atStartOfMenu: .standardEdit)
    }
}

/// Breaks the retain cycle WKUserContentController would otherwise create by
/// holding its message handler strongly.
private final class WeakScriptMessageHandler: NSObject, WKScriptMessageHandler {
    weak var target: WKScriptMessageHandler?
    init(_ target: WKScriptMessageHandler) { self.target = target }
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        target?.userContentController(controller, didReceive: message)
    }
}

// MARK: - Per-tab model (wraps one WKWebView)

final class BrowserModel: NSObject, ObservableObject, WKNavigationDelegate, WKScriptMessageHandler {
    let id = UUID()
    @Published var addressText = ""
    @Published var canGoBack = false
    @Published var canGoForward = false
    @Published var isLoading = false
    @Published var pageTitle = ""
    @Published var finishedLoads = 0   // increments each didFinish (drives auto-capture)
    @Published var isShowingContent = false   // false = shortcuts home screen, true = web page
    @Published var searchResults: [WebSearchResult] = []   // non-empty = show search results
    @Published var isSearching = false
    /// The page's real URL (addressText also holds whatever the user is typing).
    @Published var currentURL: String?
    /// Non-empty while the user has text highlighted in the page.
    @Published var selectedText = ""

    var pendingURL: String?            // lazy-load target (restored/opened tab)
    var onNavigated: (() -> Void)?     // notify the tabs model to persist
    /// Raised by the edit-menu action; the pane turns it into a chat question.
    var onAskAI: ((String) -> Void)?

    let webView: AIWebView

    private static let selectionHandlerName = "icogSelection"

    /// Mirrors the selection into native code on every change, so both the edit
    /// menu and the floating bar know whether there's a passage to ask about.
    private static let selectionScript = """
    document.addEventListener('selectionchange', function () {
      var sel = window.getSelection();
      var text = sel ? sel.toString().trim() : '';
      window.webkit.messageHandlers.\(selectionHandlerName).postMessage(text);
    });
    """

    override init() {
        let config = WKWebViewConfiguration()
        // Persistent store → cookies/sessions survive, so logins stick.
        config.websiteDataStore = .default()
        webView = AIWebView(frame: .zero, configuration: config)
        super.init()
        webView.navigationDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        // Present as mobile Safari so identity providers that sniff embedded
        // webviews (e.g. Google) are less likely to block sign-in.
        webView.customUserAgent = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1"

        let controller = webView.configuration.userContentController
        controller.add(WeakScriptMessageHandler(self), name: Self.selectionHandlerName)
        controller.addUserScript(WKUserScript(source: Self.selectionScript,
                                              injectionTime: .atDocumentEnd,
                                              forMainFrameOnly: false))
        webView.onAskAI = { [weak self] text in self?.onAskAI?(text) }
    }

    deinit {
        webView.configuration.userContentController
            .removeScriptMessageHandler(forName: Self.selectionHandlerName)
    }

    // MARK: WKScriptMessageHandler

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == Self.selectionHandlerName, let text = message.body as? String else { return }
        Task { @MainActor in
            self.selectedText = text
            self.webView.selectedText = text
        }
    }

    /// Short label for the tab chip.
    var shortTitle: String {
        if !pageTitle.isEmpty { return pageTitle }
        if let host = webView.url?.host?.replacingOccurrences(of: "www.", with: "") { return host }
        if let p = pendingURL,
           let host = URL(string: p.hasPrefix("http") ? p : "https://\(p)")?.host {
            return host.replacingOccurrences(of: "www.", with: "")
        }
        return "New Tab"
    }

    /// Current URL (or the pending one if not loaded yet) for persistence.
    var currentURLString: String? {
        webView.url?.absoluteString ?? pendingURL
    }

    /// Load the pending URL the first time this tab becomes visible.
    func loadPendingIfNeeded() {
        if webView.url == nil, let p = pendingURL {
            load(p)
        }
    }

    /// Address-bar submit: load a URL, or run a web search if it's a query.
    func submit(_ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        if Self.looksLikeURL(t) {
            load(t)
        } else {
            Task { await search(t) }
        }
    }

    /// Heuristic: treat input as a URL only if it has no spaces and a dotted host
    /// (or an explicit scheme / localhost). Everything else is a search query.
    static func looksLikeURL(_ s: String) -> Bool {
        if s.hasPrefix("http://") || s.hasPrefix("https://") { return true }
        if s.contains(" ") { return false }
        if s == "localhost" { return true }
        let host = s.split(separator: "/").first.map(String.init) ?? s
        if let tld = host.split(separator: ".").last, host.contains("."), tld.count >= 2 {
            return true
        }
        return false
    }

    func search(_ query: String) async {
        await MainActor.run {
            self.isSearching = true
            self.searchResults = []
            self.isShowingContent = false
            self.addressText = query
        }
        let results = await WebSearchService.shared.search(query: query)
        await MainActor.run {
            self.searchResults = results
            self.isSearching = false
        }
    }

    func load(_ text: String) {
        pendingURL = nil
        searchResults = []
        isSearching = false
        selectedText = ""
        webView.selectedText = ""
        var s = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !s.isEmpty else { return }
        if !s.lowercased().hasPrefix("http://") && !s.lowercased().hasPrefix("https://") {
            s = "https://" + s
        }
        guard let url = URL(string: s) else { return }
        isShowingContent = true
        webView.load(URLRequest(url: url))
    }

    /// Return to the shortcuts home screen without discarding the loaded page.
    func goHome() {
        isShowingContent = false
        searchResults = []
        isSearching = false
    }

    func goBack() { webView.goBack() }
    func goForward() { webView.goForward() }
    func reloadOrStop() {
        if isLoading { webView.stopLoading() } else { webView.reload() }
    }

    /// Extract the fully-rendered page as (url, title, outerHTML).
    func extractPage() async -> (url: String, title: String, html: String)? {
        guard let url = webView.url?.absoluteString else { return nil }
        let title = webView.title ?? url
        do {
            let result = try await webView.evaluateJavaScript("document.documentElement.outerHTML")
            if let html = result as? String, !html.isEmpty {
                return (url, title, html)
            }
        } catch {
            AppLogger.ui("Browser extractPage JS error: \(error.localizedDescription)", level: .error)
        }
        return nil
    }

    // MARK: WKNavigationDelegate

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        isLoading = true
        selectedText = ""
        self.webView.selectedText = ""
        syncNavState()
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        isLoading = false
        syncNavState()
        finishedLoads += 1
        onNavigated?()
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        isLoading = false
        syncNavState()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        isLoading = false
        syncNavState()
    }

    private func syncNavState() {
        canGoBack = webView.canGoBack
        canGoForward = webView.canGoForward
        pageTitle = webView.title ?? ""
        currentURL = webView.url?.absoluteString
        if let u = webView.url?.absoluteString { addressText = u }
    }
}

// MARK: - Tabs model

final class BrowserTabsModel: ObservableObject {
    @Published var tabs: [BrowserModel] = []
    @Published var selectedID: UUID = UUID()

    private let persists: Bool
    private let storageKey = "browserTabURLs"

    /// restore=true (Flow A) restores/persists tabs; restore=false (Flow B) is one ephemeral tab.
    init(restore: Bool, initialURL: String? = nil) {
        persists = restore
        if restore {
            let saved = UserDefaults.standard.stringArray(forKey: storageKey) ?? []
            if saved.isEmpty {
                append(url: nil)
            } else {
                saved.forEach { append(url: $0) }
            }
        } else {
            append(url: initialURL)
        }
        selectedID = tabs.first?.id ?? UUID()
    }

    var selected: BrowserModel { tabs.first { $0.id == selectedID } ?? tabs[0] }

    @discardableResult
    private func append(url: String?) -> BrowserModel {
        let m = BrowserModel()
        m.pendingURL = url
        m.onNavigated = { [weak self] in self?.persist() }
        tabs.append(m)
        return m
    }

    func addTab(url: String? = nil) {
        let m = append(url: url)
        selectedID = m.id
        persist()
    }

    func select(_ id: UUID) { selectedID = id }

    func close(_ id: UUID) {
        guard let idx = tabs.firstIndex(where: { $0.id == id }) else { return }
        let wasSelected = (id == selectedID)
        tabs.remove(at: idx)
        if tabs.isEmpty {
            addTab()  // never leave zero tabs
            return
        }
        if wasSelected {
            selectedID = tabs[min(idx, tabs.count - 1)].id
        }
        persist()
    }

    func persist() {
        guard persists else { return }
        let urls = tabs.compactMap { $0.currentURLString }.filter { !$0.isEmpty }
        UserDefaults.standard.set(urls, forKey: storageKey)
    }
}

// MARK: - WKWebView bridge

private struct BrowserWebView: UIViewRepresentable {
    let model: BrowserModel
    func makeUIView(context: Context) -> WKWebView { model.webView }
    func updateUIView(_ uiView: WKWebView, context: Context) {}
}

// MARK: - In-App Browser Screen

struct InAppBrowserView: View {
    @StateObject private var tabsModel: BrowserTabsModel

    private let tabbed: Bool
    /// Supplied by the presenter, which closes the sheet itself. `\.dismiss` is
    /// unreliable here: this view roots its own (deprecated) NavigationView, and
    /// the environment action resolves to a navigation pop that does nothing.
    private let onDone: (() -> Void)?

    /// Flow A: tabbed browser (Browse tab). Tabs persist across launches.
    init() {
        _tabsModel = StateObject(wrappedValue: BrowserTabsModel(restore: true))
        tabbed = true
        onDone = nil
    }

    /// Flow B: read one URL in a dismissable, single-tab browser.
    init(openURL: String, onDone: @escaping () -> Void) {
        _tabsModel = StateObject(wrappedValue: BrowserTabsModel(restore: false, initialURL: openURL))
        tabbed = false
        self.onDone = onDone
    }

    var body: some View {
        NavigationView {
            VStack(spacing: 0) {
                if tabbed {
                    tabStrip
                    Divider()
                }

                // The active tab, as its own observed pane so its state drives the UI.
                BrowserPane(
                    model: tabsModel.selected,
                    onDone: onDone
                )
                .id(tabsModel.selectedID)  // recreate the pane/web view on tab switch
            }
        }
    }

    // Horizontal strip of tab chips + an add button.
    private var tabStrip: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(tabsModel.tabs, id: \.id) { tab in
                    TabChip(
                        model: tab,
                        isSelected: tab.id == tabsModel.selectedID,
                        onSelect: { tabsModel.select(tab.id) },
                        onClose: { tabsModel.close(tab.id) }
                    )
                }
                Button(action: { tabsModel.addTab() }) {
                    Image(systemName: "plus")
                        .font(.system(size: 14, weight: .semibold))
                        .padding(8)
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
        }
    }
}

// MARK: - Tab chip

private struct TabChip: View {
    @ObservedObject var model: BrowserModel
    let isSelected: Bool
    let onSelect: () -> Void
    let onClose: () -> Void

    var body: some View {
        HStack(spacing: 6) {
            Text(model.shortTitle)
                .font(.caption)
                .lineLimit(1)
                .frame(maxWidth: 120)
            Button(action: onClose) {
                Image(systemName: "xmark")
                    .font(.system(size: 9, weight: .bold))
                    .foregroundColor(.secondary)
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(isSelected ? Color.blue.opacity(0.15) : Color(.systemGray6))
        .overlay(
            RoundedRectangle(cornerRadius: 8)
                .stroke(isSelected ? Color.blue : Color.clear, lineWidth: 1)
        )
        .cornerRadius(8)
        .contentShape(Rectangle())
        .onTapGesture(perform: onSelect)
    }
}

// MARK: - Browser pane (nav row + web view + AI actions) for one tab

private struct BrowserPane: View {
    @ObservedObject var model: BrowserModel
    @ObservedObject private var captureStore = BrowserCaptureStore.shared
    let onDone: (() -> Void)?

    @State private var statusMessage: String?

    /// One chat store per pane, so the session and its messages survive the
    /// panel being opened and closed.
    @StateObject private var chatStore = ChatStore()
    @State private var chatRequest: DocumentChatRequest?

    /// Capture state for whatever page is on screen right now.
    private var status: BrowserCaptureStore.Status {
        captureStore.status(for: model.currentURL)
    }

    /// The button is live when there's something to capture, or something to
    /// open. It's inert only while the backend is working.
    private var isActionDisabled: Bool {
        switch status {
        case .capturing, .processing: return true
        case .ready: return false
        case .idle, .offline, .error: return !model.isShowingContent || model.isLoading
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            // Navigation + address row (always visible above the keyboard)
            HStack(spacing: 8) {
                Button(action: { model.goHome() }) {
                    Image(systemName: "house")
                }

                Button(action: { model.goBack() }) {
                    Image(systemName: "chevron.left")
                }
                .disabled(!model.canGoBack)

                Button(action: { model.goForward() }) {
                    Image(systemName: "chevron.right")
                }
                .disabled(!model.canGoForward)

                HStack(spacing: 4) {
                    TextField("Search or enter URL", text: $model.addressText)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled(true)
                        .keyboardType(.webSearch)
                        .submitLabel(.search)
                        .onSubmit { model.submit(model.addressText) }

                    if !model.addressText.isEmpty {
                        Button(action: { model.addressText = "" }) {
                            Image(systemName: "xmark.circle.fill")
                                .foregroundColor(.secondary)
                        }
                    }
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 7)
                .background(Color(.systemGray6))
                .cornerRadius(10)

                Button(action: { model.reloadOrStop() }) {
                    Image(systemName: model.isLoading ? "xmark" : "arrow.clockwise")
                }
            }
            .padding(.horizontal)
            .padding(.vertical, 6)

            if model.isLoading {
                ProgressView().progressViewStyle(.linear)
            }

            // Web page → search results → shortcuts home, depending on state.
            ZStack(alignment: .bottom) {
                if model.isShowingContent {
                    BrowserWebView(model: model)
                } else if model.isSearching {
                    VStack(spacing: 16) {
                        ProgressView().scaleEffect(1.2)
                        Text("Searching…").font(.headline).foregroundColor(.secondary)
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(Color(.systemGroupedBackground))
                } else if !model.searchResults.isEmpty {
                    SearchResultsView(results: model.searchResults) { model.load($0) }
                } else {
                    BrowserHomeView(onOpen: { model.load($0) })
                }

                // Floating chat bar — only once this page has AI content to talk to.
                if model.isShowingContent, status.isReady, let documentId = status.documentId {
                    chatBar(documentId: documentId)
                        .transition(.move(edge: .bottom).combined(with: .opacity))
                }
            }
            .animation(.easeInOut(duration: 0.2), value: status)
            .animation(.easeInOut(duration: 0.2), value: model.selectedText.isEmpty)

            if let status = statusMessage {
                Text(status)
                    .font(.caption)
                    .padding(8)
                    .frame(maxWidth: .infinity)
                    .background(Color.green.opacity(0.15))
            }
        }
        .navigationTitle(model.pageTitle.isEmpty ? "Browse" : model.pageTitle)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .navigationBarTrailing) {
                // Mirrors DocumentDetailView's trailing "… Done" ordering, so the
                // dismiss control is in the same place in both document views.
                HStack(spacing: 16) {
                    aiActionButton
                    if let onDone {
                        Button("Done") { onDone() }
                    }
                }
            }
        }
        .sheet(item: $chatRequest) { request in
            DocumentChatSheet(request: request, store: chatStore)
                .presentationDetents([.large, .medium])
                .presentationDragIndicator(.visible)
        }
        .onAppear {
            model.loadPendingIfNeeded()
            // Highlighting a passage and choosing "Ask iCognition" opens the panel
            // with that passage already asked about.
            model.onAskAI = { text in askAboutSelection(text) }
        }
    }

    // MARK: - AI action button

    /// One button, four states: save this page → working → open the AI panel →
    /// retry after a failure.
    private var aiActionButton: some View {
        Button {
            switch status {
            case .idle, .error, .offline:
                Task { await saveCurrentPage() }
            case .capturing, .processing:
                break
            case .ready(let documentId):
                openChat(documentId: documentId)
            }
        } label: {
            switch status {
            case .capturing:
                ProgressView()
            case .processing(_, let percentage):
                if let percentage {
                    Text("\(percentage)%")
                        .font(.caption)
                        .monospacedDigit()
                        .foregroundColor(.secondary)
                } else {
                    ProgressView()
                }
            case .ready:
                Image(systemName: "sparkles")
                    .foregroundColor(.blue)
                    .symbolRenderingMode(.hierarchical)
            case .error:
                Image(systemName: "exclamationmark.triangle.fill")
                    .foregroundColor(.orange)
            case .offline:
                Image(systemName: "icloud.slash")
                    .foregroundColor(.orange)
            case .idle:
                Image(systemName: "sparkles")
            }
        }
        .disabled(isActionDisabled)
        .accessibilityLabel(accessibilityLabel)
    }

    private var accessibilityLabel: String {
        switch status {
        case .idle: return "Analyze this page with AI"
        case .capturing: return "Capturing page"
        case .processing: return "Generating AI insights"
        case .ready: return "Open AI summary and chat"
        case .offline: return "Saved offline — tap to retry"
        case .error(let message): return "Failed: \(message). Tap to retry"
        }
    }

    // MARK: - Floating chat bar

    private func chatBar(documentId: String) -> some View {
        let hasSelection = !model.selectedText.isEmpty
        return Button {
            if hasSelection {
                askAboutSelection(model.selectedText)
            } else {
                openChat(documentId: documentId)
            }
        } label: {
            HStack(spacing: 10) {
                Image(systemName: hasSelection ? "text.quote" : "sparkles")
                    .foregroundColor(.blue)
                Text(hasSelection ? "Explain the highlighted text" : "Ask about this page…")
                    .font(.subheadline)
                    .foregroundColor(.secondary)
                    .lineLimit(1)
                Spacer()
                Image(systemName: "chevron.up")
                    .font(.caption)
                    .foregroundColor(.secondary)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
            .background(.regularMaterial, in: Capsule())
            .overlay(Capsule().stroke(Color(.systemGray4), lineWidth: 0.5))
            .shadow(color: .black.opacity(0.12), radius: 8, y: 2)
        }
        .buttonStyle(.plain)
        .padding(.horizontal, 16)
        .padding(.bottom, 12)
    }

    // MARK: - Actions

    private func openChat(documentId: String, question: String? = nil) {
        chatRequest = DocumentChatRequest(
            documentId: documentId,
            title: model.pageTitle.isEmpty ? (model.currentURL ?? "This page") : model.pageTitle,
            domain: URL(string: model.currentURL ?? "")?.host?.replacingOccurrences(of: "www.", with: "") ?? "",
            question: question
        )
    }

    /// Highlight → explain. If the page hasn't been analyzed yet, capture it
    /// first so the question lands in a session that can see the document.
    private func askAboutSelection(_ text: String) {
        let passage = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !passage.isEmpty else { return }
        let question = "Explain this passage from the page I'm reading:\n\n\"\(passage)\""

        if let documentId = status.documentId {
            openChat(documentId: documentId, question: question)
            return
        }

        Task {
            await saveCurrentPage()
            if let documentId = status.documentId {
                openChat(documentId: documentId, question: question)
            } else {
                statusMessage = "Analyzing the page first — try again in a moment"
            }
        }
    }

    private func saveCurrentPage() async {
        guard let pageURL = model.currentURL else {
            statusMessage = "Nothing to capture yet"
            return
        }

        BrowserCaptureStore.shared.markCapturing(url: pageURL)
        statusMessage = nil

        guard let page = await model.extractPage() else {
            BrowserCaptureStore.shared.markError(url: pageURL, message: "Couldn't read the page content")
            statusMessage = "Couldn't read the page content"
            return
        }

        // An explicit tap on the AI button always means "analyze this page now",
        // so the backend re-runs it rather than replaying an older summary.
        let outcome = await WebCaptureService.shared.capture(
            url: page.url, title: page.title, html: page.html, forceReprocess: true
        )
        switch outcome {
        case .syncedOnline(let documentId):
            BrowserCaptureStore.shared.markProcessing(url: pageURL, documentId: documentId)
            statusMessage = "Saved — generating AI insights…"
        case .savedOffline:
            BrowserCaptureStore.shared.set(.offline, for: pageURL)
            statusMessage = "Saved locally — will sync when online"
        case .failed(let msg):
            BrowserCaptureStore.shared.markError(url: pageURL, message: msg)
            statusMessage = msg
        }
    }
}

// MARK: - Search Results (Tavily)

private struct SearchResultsView: View {
    let results: [WebSearchResult]
    let onOpen: (String) -> Void

    var body: some View {
        List(results) { result in
            Button(action: { onOpen(result.url) }) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(result.title)
                        .font(.subheadline)
                        .fontWeight(.semibold)
                        .foregroundColor(.primary)
                        .lineLimit(2)
                    Text(result.domain)
                        .font(.caption)
                        .foregroundColor(.blue)
                    Text(result.content)
                        .font(.caption)
                        .foregroundColor(.secondary)
                        .lineLimit(3)
                }
                .padding(.vertical, 4)
            }
            .buttonStyle(.plain)
        }
        .listStyle(.plain)
    }
}

// MARK: - Browser Home (Chrome-style shortcuts)

private struct BrowserHomeView: View {
    @ObservedObject private var store = BrowserShortcutsStore.shared
    let onOpen: (String) -> Void

    @State private var showingAdd = false

    private let columns = [GridItem(.adaptive(minimum: 88), spacing: 12)]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("Shortcuts")
                    .font(.headline)
                    .padding(.horizontal)

                LazyVGrid(columns: columns, alignment: .leading, spacing: 20) {
                    ForEach(store.shortcuts) { shortcut in
                        ShortcutTile(shortcut: shortcut) { onOpen(shortcut.url) }
                            .contextMenu {
                                Button(role: .destructive) {
                                    store.remove(shortcut)
                                } label: {
                                    Label("Remove", systemImage: "trash")
                                }
                            }
                    }
                    AddShortcutTile { showingAdd = true }
                }
                .padding(.horizontal)
            }
            .padding(.top, 24)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(.systemGroupedBackground))
        .sheet(isPresented: $showingAdd) {
            AddShortcutSheet()
        }
    }
}

private struct ShortcutTile: View {
    let shortcut: BrowserShortcut
    let onTap: () -> Void

    var body: some View {
        Button(action: onTap) {
            VStack(spacing: 8) {
                ZStack {
                    Circle()
                        .fill(Color(.systemBackground))
                        .frame(width: 60, height: 60)
                        .overlay(Circle().stroke(Color(.systemGray5), lineWidth: 1))

                    AsyncImage(url: shortcut.faviconURL) { image in
                        image.resizable().scaledToFit().frame(width: 32, height: 32)
                    } placeholder: {
                        Text(String(shortcut.name.prefix(1)).uppercased())
                            .font(.title3).fontWeight(.semibold)
                            .foregroundColor(.secondary)
                    }
                }
                Text(shortcut.name)
                    .font(.caption)
                    .lineLimit(1)
                    .foregroundColor(.primary)
            }
            .frame(width: 84)
        }
        .buttonStyle(.plain)
    }
}

private struct AddShortcutTile: View {
    let onTap: () -> Void

    var body: some View {
        Button(action: onTap) {
            VStack(spacing: 8) {
                ZStack {
                    Circle()
                        .fill(Color(.systemGray6))
                        .frame(width: 60, height: 60)
                    Image(systemName: "plus")
                        .font(.title2)
                        .foregroundColor(.blue)
                }
                Text("Add")
                    .font(.caption)
                    .foregroundColor(.secondary)
            }
            .frame(width: 84)
        }
        .buttonStyle(.plain)
    }
}

private struct AddShortcutSheet: View {
    @ObservedObject private var store = BrowserShortcutsStore.shared
    @Environment(\.dismiss) private var dismiss

    @State private var name = ""
    @State private var url = ""

    var body: some View {
        NavigationView {
            Form {
                Section(header: Text("Site")) {
                    TextField("Name (optional)", text: $name)
                    TextField("URL — e.g. wsj.com", text: $url)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled(true)
                        .keyboardType(.URL)
                }
            }
            .navigationTitle("Add Shortcut")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Add") {
                        store.add(name: name, url: url)
                        dismiss()
                    }
                    .disabled(url.trimmingCharacters(in: .whitespaces).isEmpty)
                }
            }
        }
    }
}
