import SwiftUI

public struct SuggestionOverlayView: View {
    let model: SuggestionOverlayModel

    public init(model: SuggestionOverlayModel) {
        self.model = model
    }

    public var body: some View {
        CompactSuggestionCard(model: model)
        .opacity(model.opacity)
        .padding(16)
        .frame(minWidth: 420, idealWidth: 520, maxWidth: 720)
        .background(Color.clear)
    }
}
