//
//  SessionChatView.swift
//  iso-app
//
//  Native SwiftUI chat view with:
//  - Real-time SSE token streaming (no reload needed)
//  - Clean sanitization stripping backend <span class="source-ref"> / <button> / <source> clutter
//    and eliminating oversized link preview cards
//  - Native iOS text selection on assistant messages with "Add to Chat" edit-menu action
//  - Quoted-text preview chip & YAML-driven Model / Thinking Level pickers
//

import SwiftUI

struct SessionChatView: View {
    let session: ICChatSession
    @ObservedObject var store: ChatStore
    /// The contextual "you recently bookmarked …" library overview. Off when the
    /// surface already shows what the conversation is about (the browser's AI
    /// panel, which leads with this document's own analysis).
    var showsWelcomeMessage: Bool = true
    @Environment(\.presentationMode) var presentationMode

    @State private var inputText: String = ""
    @FocusState private var isComposerFocused: Bool

    var body: some View {
        VStack(spacing: 0) {
            if store.isLoading && store.messages.isEmpty {
                ProgressView()
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                messagesScrollView
            }

            // Live tool/research status indicator while streaming
            if let status = store.statusText, !status.isEmpty {
                HStack(spacing: 6) {
                    ProgressView()
                        .scaleEffect(0.7)
                    Text(status)
                        .font(.caption)
                        .foregroundColor(.secondary)
                    Spacer()
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 4)
                .background(Color(.systemBackground))
            }

            // Quoted passage banner when user selected text and tapped "Add to Chat"
            if let quoted = store.quotedText, !quoted.isEmpty {
                quotedPassageBar(quoted)
            }

            // Native chat composer + send button
            composerBar

            // Compact YAML-driven Model + Thinking Level controls bar
            modelControlsBar
        }
        .navigationTitle(session.title)
        .task {
            async let configTask: Void = store.loadChatConfig()

            if store.activeSession?.id != session.id {
                await store.switchActiveSession(session)
            } else if store.messages.isEmpty {
                await store.loadMessages(for: session.id)
            }

            _ = await configTask

            if showsWelcomeMessage && store.messages.isEmpty {
                await store.fetchWelcomeMessage(for: session)
            }

            if store.quotedText != nil {
                isComposerFocused = true
            }
        }
        .onChange(of: store.composerFocusTrigger) { _, _ in
            isComposerFocused = true
        }
    }

    // MARK: - Messages List

    private var messagesScrollView: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 12) {
                    ForEach(store.messages) { msg in
                        messageRow(msg)
                            .id(msg.id)
                    }
                    Color.clear
                        .frame(height: 1)
                        .id("bottom-anchor")
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
            }
            .scrollDismissesKeyboard(.interactively)
            .onChange(of: store.messages.count) { _, _ in
                withAnimation(.easeOut(duration: 0.2)) {
                    proxy.scrollTo("bottom-anchor", anchor: .bottom)
                }
            }
            .onChange(of: store.streamingContent) { _, _ in
                proxy.scrollTo("bottom-anchor", anchor: .bottom)
            }
            .onAppear {
                proxy.scrollTo("bottom-anchor", anchor: .bottom)
            }
        }
    }

    @ViewBuilder
    private func messageRow(_ msg: ICChatMessage) -> some View {
        let isUser = msg.role == .user
        let isLiveStreamingBubble = msg.id == -1
        let cleanText = Self.sanitizeMessageText(msg.content)

        HStack(alignment: .top) {
            if isUser {
                Spacer(minLength: 48)
                Text(cleanText)
                    .font(.body)
                    .foregroundColor(.white)
                    .textSelection(.enabled)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 10)
                    .background(Color.blue)
                    .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
            } else {
                VStack(alignment: .leading, spacing: 6) {
                    if isLiveStreamingBubble && cleanText.isEmpty {
                        HStack(spacing: 8) {
                            ProgressView()
                                .scaleEffect(0.8)
                            Text(store.statusText ?? "Thinking…")
                                .font(.callout)
                                .foregroundColor(.secondary)
                        }
                    } else if isLiveStreamingBubble {
                        // Fast pure-SwiftUI rendering while tokens stream in live
                        MarkdownText(markdown: cleanText)
                    } else {
                        // Native selectable text with "Add to Chat" menu action
                        MarkdownText(markdown: cleanText) { selected in
                            store.addSelectionToChat(selected)
                        }
                    }
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 10)
                .background(Color(.systemGray6))
                .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                Spacer(minLength: 24)
            }
        }
    }

    // MARK: - Quoted Passage Chip

    private func quotedPassageBar(_ quoted: String) -> some View {
        HStack(alignment: .top, spacing: 8) {
            RoundedRectangle(cornerRadius: 2)
                .fill(Color.indigo)
                .frame(width: 3)
            VStack(alignment: .leading, spacing: 2) {
                Text("Quoted text")
                    .font(.caption2)
                    .fontWeight(.semibold)
                    .foregroundColor(.indigo)
                Text(quoted)
                    .font(.caption)
                    .foregroundColor(.secondary)
                    .lineLimit(2)
            }
            Spacer()
            Button {
                store.clearQuotedText()
            } label: {
                Image(systemName: "xmark.circle.fill")
                    .foregroundColor(.secondary)
                    .font(.subheadline)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Clear quoted text")
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 6)
        .background(Color(.secondarySystemBackground))
        .overlay(Divider(), alignment: .top)
    }

    // MARK: - Composer Bar

    private var canSend: Bool {
        let hasText = !inputText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        let hasQuote = !(store.quotedText?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true)
        return (hasText || hasQuote) && !store.isStreaming
    }

    private var composerBar: some View {
        HStack(alignment: .bottom, spacing: 8) {
            TextField(
                store.quotedText != nil ? "Ask about the quoted text…" : "Type a message…",
                text: $inputText,
                axis: .vertical
            )
            .lineLimit(1...5)
            .textFieldStyle(.plain)
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .background(Color(.secondarySystemBackground))
            .clipShape(RoundedRectangle(cornerRadius: 18, style: .continuous))
            .focused($isComposerFocused)
            .disabled(store.isStreaming)
            .onSubmit {
                if canSend { sendCurrentMessage() }
            }

            Button(action: sendCurrentMessage) {
                Image(systemName: "arrow.up.circle.fill")
                    .font(.system(size: 30))
                    .foregroundColor(canSend ? .blue : Color(.systemGray3))
            }
            .disabled(!canSend)
            .accessibilityLabel("Send message")
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 8)
        .background(Color(.systemBackground))
        .overlay(Divider(), alignment: .top)
    }

    private func sendCurrentMessage() {
        let typed = inputText.trimmingCharacters(in: .whitespacesAndNewlines)
        let quote = store.quotedText?.trimmingCharacters(in: .whitespacesAndNewlines)

        let payload: String
        if let quote, !quote.isEmpty {
            let quotedLines = quote
                .components(separatedBy: .newlines)
                .map { "> \($0)" }
                .joined(separator: "\n")
            if typed.isEmpty {
                payload = "Explain this:\n\n\(quotedLines)"
            } else {
                payload = "\(quotedLines)\n\n\(typed)"
            }
        } else {
            payload = typed
        }

        guard !payload.isEmpty else { return }
        inputText = ""
        store.clearQuotedText()
        isComposerFocused = false

        Task {
            await store.sendMessage(payload)
        }
    }

    // MARK: - Model & Thinking Level Selector Bar

    private var modelControlsBar: some View {
        HStack(spacing: 8) {
            Menu {
                ForEach(store.chatConfig.models) { model in
                    Button {
                        store.setSelectedModel(model.id)
                    } label: {
                        if model.id == store.selectedModel {
                            Label(model.label, systemImage: "checkmark")
                        } else {
                            Text(model.label)
                        }
                    }
                }
            } label: {
                HStack(spacing: 4) {
                    Image(systemName: "sparkles")
                        .font(.caption2)
                    Text(store.currentModelOption?.shortLabel ?? store.selectedModel)
                        .font(.caption)
                        .fontWeight(.medium)
                    Image(systemName: "chevron.up.chevron.down")
                        .font(.system(size: 9))
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 5)
                .background(Color(.secondarySystemBackground))
                .foregroundColor(.primary)
                .clipShape(Capsule())
            }
            .disabled(store.isStreaming)

            if !store.availableThinkingLevels.isEmpty {
                Menu {
                    ForEach(store.availableThinkingLevels, id: \.self) { level in
                        Button {
                            store.setSelectedThinkingLevel(level)
                        } label: {
                            if level == store.selectedThinkingLevel {
                                Label(formatThinkingLabel(level), systemImage: "checkmark")
                            } else {
                                Text(formatThinkingLabel(level))
                            }
                        }
                    }
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: "brain")
                            .font(.caption2)
                        Text(formatThinkingLabel(store.selectedThinkingLevel))
                            .font(.caption)
                            .fontWeight(.medium)
                        Image(systemName: "chevron.up.chevron.down")
                            .font(.system(size: 9))
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5)
                    .background(Color(.secondarySystemBackground))
                    .foregroundColor(.secondary)
                    .clipShape(Capsule())
                }
                .disabled(store.isStreaming)
            }

            Spacer()
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 6)
        .background(Color(.systemBackground))
        .overlay(Divider(), alignment: .top)
    }

    private func formatThinkingLabel(_ level: String) -> String {
        switch level.lowercased() {
        case "minimal": return "Minimal"
        case "low": return "Low"
        case "medium": return "Medium"
        case "high": return "High"
        case "xhigh": return "Extra High"
        default: return level.capitalized
        }
    }

    // MARK: - Message Sanitization (strips <span class="source-ref">, <button>, <source> tags)

    static func sanitizeMessageText(_ raw: String) -> String {
        var text = raw

        // 1. Remove <button class="source-info-btn"...>...</button> (including inner <i ...></i>)
        text = text.replacingOccurrences(
            of: #"(?s)<button\b[^>]*>.*?</button>"#,
            with: "",
            options: [.regularExpression, .caseInsensitive]
        )

        // 2. Unwrap <span class="source-ref"...>Title</span> → Title
        text = text.replacingOccurrences(
            of: #"(?s)<span\b[^>]*>(.*?)</span>"#,
            with: "$1",
            options: [.regularExpression, .caseInsensitive]
        )

        // 3. Remove <source web_id="..." .../> and <source doc_id="..."/> markers completely
        text = text.replacingOccurrences(
            of: #"(?s)\s*<source\b[^>]*?/?>(\s*</source>)?"#,
            with: "",
            options: [.regularExpression, .caseInsensitive]
        )

        // 4. Convert basic legacy HTML layout tags to Markdown / newlines
        text = text.replacingOccurrences(of: #"<br\s*/?>"#, with: "\n", options: [.regularExpression, .caseInsensitive])
        text = text.replacingOccurrences(of: #"</p>"#, with: "\n\n", options: [.regularExpression, .caseInsensitive])
        text = text.replacingOccurrences(of: #"<p\b[^>]*>"#, with: "", options: [.regularExpression, .caseInsensitive])
        text = text.replacingOccurrences(of: #"<li\b[^>]*>"#, with: "\n- ", options: [.regularExpression, .caseInsensitive])
        text = text.replacingOccurrences(of: #"</li>"#, with: "", options: [.regularExpression, .caseInsensitive])
        text = text.replacingOccurrences(of: #"(?s)<strong>(.*?)</strong>"#, with: "**$1**", options: [.regularExpression, .caseInsensitive])
        text = text.replacingOccurrences(of: #"(?s)<b>(.*?)</b>"#, with: "**$1**", options: [.regularExpression, .caseInsensitive])
        text = text.replacingOccurrences(of: #"(?s)<em>(.*?)</em>"#, with: "*$1*", options: [.regularExpression, .caseInsensitive])

        // 5. Strip any remaining stray HTML tags (e.g. <div>, <ul>, <i>)
        text = text.replacingOccurrences(
            of: #"</?(?:div|ul|ol|i|span|a|h[1-6])\b[^>]*>"#,
            with: "",
            options: [.regularExpression, .caseInsensitive]
        )

        // 6. Decode HTML entities (including &#x27;, &#039;, &amp;, &quot;, etc.)
        text = decodeHTMLEntities(text)

        // 7. Tidy extra blank lines & spaces before punctuation left by stripped source markers
        text = text.replacingOccurrences(of: #" +([.,;:!?])"#, with: "$1", options: .regularExpression)
        text = text.replacingOccurrences(of: #"\n{3,}"#, with: "\n\n", options: .regularExpression)

        return text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private static func decodeHTMLEntities(_ input: String) -> String {
        var s = input
        let entities: [(String, String)] = [
            ("&amp;", "&"),
            ("&lt;", "<"),
            ("&gt;", ">"),
            ("&quot;", "\""),
            ("&#x27;", "'"),
            ("&#39;", "'"),
            ("&#039;", "'"),
            ("&apos;", "'"),
            ("&nbsp;", " "),
            ("&mdash;", "—"),
            ("&ndash;", "–")
        ]
        for (entity, replacement) in entities {
            s = s.replacingOccurrences(of: entity, with: replacement)
        }
        return s
    }
}
