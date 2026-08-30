//
//  WebCaptureService.swift
//  iso-app
//
//  Captures a page's fully-rendered HTML from the in-app browser (where the user
//  is authenticated) and feeds it into the existing offline-first pipeline:
//  save to Core Data first, then POST the full HTML to the backend when online.
//
//  Because capture happens in a webview the user is logged into, paywalled text
//  (WSJ, Substack, …) is included — no server-side impersonation needed.
//

import Foundation
import CoreData
import FirebaseAuth

@MainActor
final class WebCaptureService {
    static let shared = WebCaptureService()
    private init() {}

    enum Outcome {
        case syncedOnline(documentId: String?)  // saved + pushed to backend
        case savedOffline                       // saved locally, backend unreachable
        case failed(String)                     // couldn't read/save the page
    }

    /// Capture a page: save locally (source of truth), then sync the full HTML to
    /// the backend if reachable. Re-capturing an existing URL updates it — the
    /// backend detects the changed raw_html and re-runs AI processing.
    ///
    /// `forceReprocess` marks this as a deliberate "analyze this page" action:
    /// the backend re-runs the analysis even when the captured HTML is
    /// byte-identical to what it already has, instead of handing back the old
    /// summary. The locally cached summary is dropped to match.
    func capture(url: String, title: String, html: String, forceReprocess: Bool = false) async -> Outcome {
        let trimmedURL = url.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedURL.isEmpty, !html.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return .failed("No page content to capture")
        }
        let cleanTitle = title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? trimmedURL : title
        let domain = (URL(string: trimmedURL)?.host ?? trimmedURL).replacingOccurrences(of: "www.", with: "")

        // 1. Save/update locally — the offline-first source of truth. The HTML is
        //    stored in `content` so the Source tab renders it even before syncing.
        let article = ArticleData(
            url: trimmedURL,
            title: cleanTitle,
            domain: domain,
            content: html,
            savedAt: Date()
        )
        SharedDataManager.shared.saveArticleData(article)
        ContentManager.shared.loadArticles()
        AppLogger.content("In-app capture saved locally: \(cleanTitle) (\(html.count) chars)", level: .info)

        // 2. Only push to the backend when it's reachable.
        let (online, _) = await NetworkConnectivityTest.shared.testCurrentBackend()
        guard online else {
            AppLogger.content("Backend unreachable — captured '\(cleanTitle)' offline", level: .info)
            return .savedOffline
        }

        guard let bookmark = await postBookmark(url: trimmedURL, title: cleanTitle, html: html, domain: domain, forceReprocess: forceReprocess) else {
            return .savedOffline  // saved locally; can be synced later
        }

        // A fresh analysis is on its way — don't let the old one be served from
        // the local cache in the meantime.
        if forceReprocess, let docId = bookmark.documentId {
            AIContentCacheService.shared.clearCache(documentId: String(docId))
        }

        // 3. Persist backend IDs locally so the article is marked Synced.
        await updateArticleBackendIds(
            url: trimmedURL,
            bookmarkId: String(bookmark.id),
            documentId: bookmark.documentId.map(String.init)
        )
        ContentManager.shared.loadArticles()

        // 4. Fall back to polling only if the realtime stream isn't connected.
        if let docId = bookmark.documentId, !NotificationStreamService.shared.isConnected {
            DocumentPollingService.shared.startPolling(documentId: String(docId))
        }

        return .syncedOnline(documentId: bookmark.documentId.map(String.init))
    }

    // MARK: - Backend

    /// POST /bookmarks/ with the full HTML. The backend creates a new bookmark or,
    /// for an existing URL, updates raw_html + reprocesses (see bookmarks.py).
    private func postBookmark(url: String, title: String, html: String, domain: String, forceReprocess: Bool) async -> BookmarkData? {
        let payload: [String: Any] = [
            "url": url,
            "title": title,
            "description": "",
            "content": html,  // raw rendered HTML (authenticated capture)
            "metadata": [
                "domain": domain,
                "source": "ios_in_app_browser",
                "timestamp": Date().timeIntervalSince1970,
                "hasLocalHTML": true,
                "contentStatus": "full",
                "force_reprocess": forceReprocess
            ]
        ]

        do {
            // Proactively refresh the token like the share-extension capture path.
            if let user = Auth.auth().currentUser {
                _ = try? await user.getIDToken(forcingRefresh: true)
            }
            let body = try JSONSerialization.data(withJSONObject: payload)
            let (data, status) = try await HTTPClient.shared.post(endpoint: "/bookmarks/", body: body, requiresAuth: true)
            guard status == 200 || status == 201 else {
                AppLogger.network("In-app capture bookmark failed: HTTP \(status)", level: .error)
                return nil
            }
            return try JSONDecoder().decode(BookmarkData.self, from: data)
        } catch {
            AppLogger.network("In-app capture bookmark error: \(error.localizedDescription)", level: .error)
            return nil
        }
    }

    private func updateArticleBackendIds(url: String, bookmarkId: String, documentId: String?) async {
        let context = CoreDataStack.shared.newBackgroundContext()
        await context.perform {
            let request: NSFetchRequest<Article> = Article.fetchRequest()
            request.predicate = NSPredicate(format: "url == %@", url)
            request.fetchLimit = 1
            do {
                if let article = try context.fetch(request).first {
                    article.backendBookmarkId = bookmarkId
                    article.backendDocumentId = documentId
                    article.lastSyncedAt = Date()
                    try context.save()
                }
            } catch {
                AppLogger.storage("Failed to update captured article IDs: \(error.localizedDescription)", level: .error)
            }
        }
    }
}
