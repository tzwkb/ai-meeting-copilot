import SwiftUI

public struct SuggestionOverlayView: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    let model: SuggestionOverlayModel

    public init(model: SuggestionOverlayModel) {
        self.model = model
    }

    public var body: some View {
        VStack(spacing: 0) {
            CompactSuggestionCard(model: model)
            if model.isExpanded {
                ScrollView(.vertical) {
                    ExpandedSuggestionDetail(model: model)
                }
                .accessibilityIdentifier("suggestion-details-scroll")
                .transition(.opacity.combined(with: .move(edge: .top)))
            }
        }
        .frame(minWidth: 420, idealWidth: 520, maxWidth: 720)
        .opacity(model.opacity)
        .animation(reduceMotion ? nil : .easeOut(duration: 0.18), value: model.isExpanded)
        .padding(16)
        .background(Color.clear)
    }
}
