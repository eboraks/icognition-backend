//
//  WebSearchService.swift
//  iso-app
//
//  Web search for the in-app browser's address bar, backed by the backend's
//  Tavily-powered /api/v1/search/web endpoint. Lets the user type a query
//  (not just a URL) and get clean, ad-free results.
//

import Foundation

struct WebSearchResult: Identifiable, Decodable {
    let title: String
    let url: String
    let content: String
    let domain: String

    var id: String { url }
}

private struct WebSearchResponse: Decodable {
    let query: String
    let results: [WebSearchResult]
}

final class WebSearchService {
    static let shared = WebSearchService()
    private init() {}

    func search(query: String) async -> [WebSearchResult] {
        guard let encoded = query.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) else {
            return []
        }
        do {
            let (data, statusCode) = try await HTTPClient.shared.get(
                endpoint: "/api/v1/search/web?query=\(encoded)",
                requiresAuth: true
            )
            guard statusCode == 200 else {
                AppLogger.network("Web search returned HTTP \(statusCode)", level: .warning)
                return []
            }
            return (try? JSONDecoder().decode(WebSearchResponse.self, from: data))?.results ?? []
        } catch {
            AppLogger.network("Web search failed: \(error.localizedDescription)", level: .error)
            return []
        }
    }
}
