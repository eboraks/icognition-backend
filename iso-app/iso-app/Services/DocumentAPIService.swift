//
//  DocumentAPIService.swift
//  iso-app
//
//  Service for fetching document data with AI content from the backend
//

import Foundation
import os.log

/// Service for fetching document data with AI content from the backend
class DocumentAPIService {
    static let shared = DocumentAPIService()
    
    private let logger = Logger(subsystem: "com.icognition.iso-app", category: "DocumentAPIService")
    private let httpClient = HTTPClient.shared
    
    private init() {}
    
    /// Fetches document data with AI-generated content
    /// - Parameter documentId: The document ID from the backend
    /// - Returns: DocumentData with AI content or nil if failed
    func fetchDocument(documentId: String) async -> DocumentData? {
        
        logger.info("🔍 DocumentAPIService: Fetching document \(documentId)")
        
        do {
            let (data, statusCode) = try await httpClient.get(endpoint: "/documents/\(documentId)", requiresAuth: true)
            
            logger.info("📥 DocumentAPIService: Document response status \(statusCode)")
            
            if statusCode == 200 {
                let documentData = try JSONDecoder().decode(DocumentData.self, from: data)
                logger.info("✅ DocumentAPIService: Document fetched successfully")
                
                // Log AI content status
                if let markdown = documentData.aiMarkdownContent, !markdown.isEmpty {
                    logger.info("📝 DocumentAPIService: AI Markdown content available (\(markdown.count) chars)")
                } else {
                    logger.info("⚠️ DocumentAPIService: No AI Markdown content available")
                }
                
                return documentData
            } else {
                logger.error("❌ DocumentAPIService: Document API returned status \(statusCode)")
                if let responseString = String(data: data, encoding: .utf8) {
                    logger.error("📄 DocumentAPIService: Response body: \(responseString)")
                }
                return nil
            }
            
        } catch {
            logger.error("❌ DocumentAPIService: Document fetch failed: \(error.localizedDescription)")
            return nil
        }
    }
    
    /// Checks if document has AI content available
    /// - Parameter documentId: The document ID
    /// - Returns: True if document has ai_markdown_content
    func hasAIContent(documentId: String) async -> Bool {
        guard let document = await fetchDocument(documentId: documentId) else {
            return false
        }
        return document.aiMarkdownContent != nil && !document.aiMarkdownContent!.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    /// Marks a document as read (recording `opened_at` on the backend) or unread (`isRead = false`).
    func markDocumentRead(documentId: String, isRead: Bool = true) async -> DocumentData? {
        logger.info("📖 DocumentAPIService: Marking document \(documentId) as \(isRead ? "read" : "unread")")
        do {
            let endpoint = "/documents/\(documentId)/read?is_read=\(isRead ? "true" : "false")"
            let (data, statusCode) = try await httpClient.post(endpoint: endpoint, body: nil, requiresAuth: true)
            if statusCode == 200 {
                return try? JSONDecoder().decode(DocumentData.self, from: data)
            } else {
                logger.warning("⚠️ DocumentAPIService: markDocumentRead returned status \(statusCode)")
                return nil
            }
        } catch {
            logger.warning("⚠️ DocumentAPIService: markDocumentRead failed: \(error.localizedDescription)")
            return nil
        }
    }

    /// Triggers the backend daily newsletter pipeline for unread emails carrying the Gmail "Newsletters" label.
    func runNewsletterAnalysis() async throws -> NewsletterAnalysisResponse {
        logger.info("📰 DocumentAPIService: Triggering newsletter analysis job...")
        let (data, statusCode) = try await httpClient.post(
            endpoint: "/jobs/daily-newsletter-report",
            body: nil,
            requiresAuth: true,
            timeout: 240.0
        )

        guard (200...299).contains(statusCode) else {
            if let errorDict = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let detail = errorDict["detail"] as? String {
                throw NSError(
                    domain: "NewsletterAnalysis",
                    code: statusCode,
                    userInfo: [NSLocalizedDescriptionKey: detail]
                )
            }
            throw HTTPClientError.serverError(statusCode)
        }

        return try JSONDecoder().decode(NewsletterAnalysisResponse.self, from: data)
    }
}

/// Summary returned by POST /jobs/daily-newsletter-report
struct NewsletterAnalysisResponse: Decodable {
    let status: String
    let date: String?
    let threadsFound: Int
    let threadsProcessed: Int
    let skipped: Int
    let itemsSaved: Int
    let documentsCreated: Int

    enum CodingKeys: String, CodingKey {
        case status
        case date
        case threadsFound = "threads_found"
        case threadsProcessed = "threads_processed"
        case skipped
        case itemsSaved = "items_saved"
        case documentsCreated = "documents_created"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        status = (try? c.decode(String.self, forKey: .status)) ?? "ok"
        date = try? c.decodeIfPresent(String.self, forKey: .date)
        threadsFound = (try? c.decode(Int.self, forKey: .threadsFound)) ?? 0
        threadsProcessed = (try? c.decode(Int.self, forKey: .threadsProcessed)) ?? 0
        skipped = (try? c.decode(Int.self, forKey: .skipped)) ?? 0
        itemsSaved = (try? c.decode(Int.self, forKey: .itemsSaved)) ?? 0
        documentsCreated = (try? c.decode(Int.self, forKey: .documentsCreated)) ?? 0
    }
}

