//
//  BackendEnvironmentManager.swift
//  iso-app
//
//  Manages backend environment configuration with UserDefaults storage
//

import Foundation
import os.log

/// Backend environment options for API connectivity
///
/// - Development: local backend running on your Mac.
///   - Simulator: always uses http://localhost:8000
///   - Device: uses `http://<developmentHost>:8000`, where the host is an
///     editable Settings field (stored in UserDefaults) — no recompile needed
///     when your Mac's LAN IP changes. Defaults to `defaultDevHost`.
/// - Staging: hosted staging server (https://stg.api.icognition.ai)
/// - Production: hosted production server (https://api.icognition.ai)
enum BackendEnvironment: String, CaseIterable {
    case development = "development"
    case staging = "staging"
    case production = "production"

    /// UserDefaults key for the editable development device host (IP or hostname, no scheme/port).
    static let devHostKey = "developmentDeviceHost"
    /// Fallback development host used until the user sets one in Settings.
    static let defaultDevHost = "192.168.86.206"

    var label: String {
        switch self {
        case .development:
            return "Development"
        case .staging:
            return "Staging"
        case .production:
            return "Production"
        }
    }

    /// Returns the base URL for the selected environment.
    ///
    /// Development on a physical device resolves the host from UserDefaults
    /// (`devHostKey`) so it can be changed in Settings without rebuilding.
    var baseURL: String {
        switch self {
        case .development:
            #if targetEnvironment(simulator)
                return "http://localhost:8000"
            #else
                let host = UserDefaults.standard.string(forKey: BackendEnvironment.devHostKey)?
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                let resolved = (host?.isEmpty == false ? host! : BackendEnvironment.defaultDevHost)
                return "http://\(resolved):8000"
            #endif
        case .staging:
            return "https://stg.api.icognition.ai"
        case .production:
            return "https://api.icognition.ai"
        }
    }
}

/// Manages backend environment configuration with persistent storage
///
/// This singleton manages the current backend environment selection and the
/// editable development host, providing the base URL for API requests. Both
/// preferences persist in UserDefaults and load on app launch.
class BackendEnvironmentManager: ObservableObject {
    static let shared = BackendEnvironmentManager()

    private let environmentKey = "backendEnvironment"

    @Published var currentEnvironment: BackendEnvironment {
        didSet {
            saveEnvironment()
            AppLogger.network("Backend environment changed to: \(currentEnvironment.label) (\(currentEnvironment.baseURL))", level: .info)
        }
    }

    /// Editable host (IP or hostname) used for Development on a physical device.
    /// Persisted to UserDefaults; changing it updates the Development base URL live.
    @Published var developmentHost: String {
        didSet {
            let cleaned = developmentHost.trimmingCharacters(in: .whitespacesAndNewlines)
            UserDefaults.standard.set(cleaned, forKey: BackendEnvironment.devHostKey)
            AppLogger.network("Development host set to: \(cleaned)", level: .info)
        }
    }

    var currentBaseURL: String {
        return currentEnvironment.baseURL
    }

    private init() {
        // Load saved environment or default to development for local testing
        if let savedValue = UserDefaults.standard.string(forKey: environmentKey),
           let environment = BackendEnvironment(rawValue: savedValue) {
            self.currentEnvironment = environment
        } else {
            // Default to development for local testing convenience
            self.currentEnvironment = .development
        }

        // Load saved development host or fall back to the default
        let savedHost = UserDefaults.standard.string(forKey: BackendEnvironment.devHostKey)
        self.developmentHost = (savedHost?.isEmpty == false ? savedHost! : BackendEnvironment.defaultDevHost)

        AppLogger.network("Loaded backend environment: \(currentEnvironment.label) (\(currentEnvironment.baseURL))", level: .info)
    }

    private func saveEnvironment() {
        UserDefaults.standard.set(currentEnvironment.rawValue, forKey: environmentKey)
        AppLogger.network("Saved backend environment: \(currentEnvironment.label)", level: .debug)
    }

    func setEnvironment(_ environment: BackendEnvironment) {
        currentEnvironment = environment
    }
}
