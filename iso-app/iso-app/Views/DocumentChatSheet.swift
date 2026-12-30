//
//  DocumentChatSheet.swift
//  iso-app
//
//  The browser's AI panel: the document's bullet-point summary on top, a live
//  chat with the same document below. Mirrors the Chrome extension, where the
//  summary and the conversation live in one surface.
//
//  The chat session is document-scoped, but retrieval is not limited to this
//  document — see document_service.get_relevant_documents_with_chunks_for_chat,
//  which only narrows by scope for collections. So the agent answers from this
//  article *and* the wider library, with the research / social-post skills
//  reachable through the usual "/" commands.
//

import SwiftUI

/// One request to open the panel. A new id re-opens it (and re-sends `question`).
struct DocumentChatRequest: Identifiable {
    let id = UUID()
    let documentId: String
    let title: String
    let domain: String
    /// Sent automatically as soon as the session is ready (highlight → explain).
    var question: String?
}

struct DocumentChatSheet: View {
    let request: DocumentChatRequest
    @ObservedObject var store: ChatStore

    @Environment(\.dismiss) private var dismiss

    @State private var session: ICChatSession?
    @State private var summary: String?
    @State private var isLoadingSummary = true
    @State private var summaryExpanded = true
    @State private var hasSentQuestion = false

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            summarySection
            Divider()
            chatSection
        }
        .task { await start() }
        .onChange(of: store.messages.count) { _, count in
            // Once the conversation starts, hand the room to the chat.
            if count > 0 && summaryExpanded {
                withAnimation { summaryExpanded = false }
            }
        }
    }

    // MARK: - Header

    private var header: some View {
        HStack(alignment: .top, spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(request.title)
                    .font(.subheadline)
                    .fontWeight(.semibold)
                    .lineLimit(2)
                Text(request.domain)
                    .font(.caption)
                    .foregroundColor(.secondary)
            }
            Spacer()
            Button("Done") { dismiss() }
                .font(.subheadline)
        }
        .padding(.horizontal)
        .padding(.top, 12)
        .padding(.bottom, 10)
    }

    // MARK: - Summary

    /// The analysis reads as the conversation's opening turn: same bubble shape,
    /// tint and type as an assistant message, just pinned above the thread.
    private var summarySection: some View {
        VStack(alignment: .leading, spacing: 0) {
            Button {
                withAnimation { summaryExpanded.toggle() }
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: "text.alignleft")
                    Text("AI Analysis")
                        .font(.subheadline)
                        .fontWeight(.semibold)
                    Spacer()
                    Image(systemName: summaryExpanded ? "chevron.up" : "chevron.down")
                        .font(.caption)
                }
                .foregroundColor(.secondary)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .padding(.horizontal)
            .padding(.vertical, 10)

            if summaryExpanded {
                summaryBody
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            }
        }
        .frame(maxHeight: summaryExpanded ? .infinity : nil)
    }

    @ViewBuilder
    private var summaryBody: some View {
        if isLoadingSummary {
            HStack(spacing: 10) {
                ProgressView()
                Text("Loading AI insights…")
                    .font(.callout)
                    .foregroundColor(.secondary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal)
            .padding(.bottom, 12)
        } else if let summary, !summary.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            ScrollView {
                MarkdownText(markdown: summary) { selected in
                    store.addSelectionToChat(selected)
                    withAnimation { summaryExpanded = false }
                }
                .foregroundColor(.primary)
                .padding(.horizontal, 14)
                .padding(.vertical, 12)
                .background(Color(.systemGray6))
                .clipShape(RoundedRectangle(cornerRadius: 18, style: .continuous))
                .padding(.horizontal)
                .padding(.bottom, 12)
            }
        } else {
            Text("No AI insights for this page yet.")
                .font(.callout)
                .foregroundColor(.secondary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal)
                .padding(.bottom, 12)
        }
    }

    // MARK: - Chat

    private var chatSection: some View {
        Group {
            if let session {
                // No contextual library overview here — the analysis above
                // already says what this conversation is about.
                SessionChatView(session: session, store: store, showsWelcomeMessage: false)
            } else {
                VStack(spacing: 12) {
                    ProgressView()
                    Text("Starting chat…")
                        .font(.caption)
                        .foregroundColor(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        // While the analysis is expanded it takes the screen, but the composer
        // stays reachable so the first question is always one tap away.
        .frame(minHeight: summaryExpanded ? 132 : nil)
    }

    // MARK: - Loading

    @MainActor
    private func start() async {
        async let summaryTask: Void = loadSummary()
        async let sessionTask: Void = openSession()
        _ = await (summaryTask, sessionTask)
        await sendPendingQuestion()
    }

    @MainActor
    private func loadSummary() async {
        if let cached = AIContentCacheService.shared.getCachedContent(documentId: request.documentId),
           let markdown = cached.markdownContent,
           !markdown.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            summary = markdown
            isLoadingSummary = false
            return
        }

        let document = await DocumentAPIService.shared.fetchDocument(documentId: request.documentId)
        if let md = document?.aiMarkdownContent,
           !md.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            AIContentCacheService.shared.saveMarkdown(documentId: request.documentId, markdown: md)
        }
        summary = document?.aiMarkdownContent
        isLoadingSummary = false
    }

    @MainActor
    private func openSession() async {
        guard let scopeId = Int(request.documentId) else {
            AppLogger.ui("Browser chat: invalid document id \(request.documentId)", level: .warning)
            return
        }
        guard let opened = await store.getOrCreateSession(
            scopeType: .document,
            scopeId: scopeId,
            title: request.title
        ) else {
            AppLogger.ui("Browser chat: failed to open a session for document \(request.documentId)", level: .error)
            return
        }
        session = opened
        await store.switchActiveSession(opened)
    }

    /// A highlight-and-explain request is sent as soon as the session is live.
    @MainActor
    private func sendPendingQuestion() async {
        guard !hasSentQuestion,
              let question = request.question?.trimmingCharacters(in: .whitespacesAndNewlines),
              !question.isEmpty,
              session != nil else { return }
        hasSentQuestion = true
        summaryExpanded = false
        await store.sendMessage(question)
    }
}
