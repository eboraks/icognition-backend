//
//  URLCanonical.swift
//  iso-app
//
//  Canonical URL helper — mirrors the Chrome extension's cleanUrl()
//  (chrome-extension/src/composables/utils.js) so bookmark dedup keys match
//  across clients: strip the query string + fragment, keep scheme/host/port/path.
//

import Foundation

enum URLCanonical {
    /// Canonicalize a URL to a dedup-stable form: `scheme://host[:port]/path`
    /// with the query and fragment removed. For non-http(s) URLs or unparseable
    /// input, the original string is returned unchanged (matching the extension).
    static func clean(_ url: String) -> String {
        guard !url.isEmpty else { return url }

        // Best-effort percent-decode, like the extension's decodeURIComponent.
        let decoded = url.removingPercentEncoding ?? url

        guard var components = URLComponents(string: decoded) else { return url }

        // Only canonicalize http(s); leave data:, file:, custom schemes as-is.
        guard let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              let host = components.host else {
            return url
        }

        // Drop query + fragment; keep scheme + host(+port) + path.
        components.query = nil
        components.fragment = nil

        var result = "\(scheme)://\(host)"
        if let port = components.port {
            result += ":\(port)"
        }
        result += components.path
        return result
    }
}
