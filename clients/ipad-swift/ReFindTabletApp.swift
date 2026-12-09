import SwiftUI

@main
@MainActor
struct ReFindTabletApp: App {
    var body: some Scene {
        WindowGroup {
            ConnectionView()
                .preferredColorScheme(.light)
        }
    }
}
