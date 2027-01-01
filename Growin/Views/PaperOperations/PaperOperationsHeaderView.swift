import SwiftUI

struct PaperOperationsHeaderView: View {
    var body: some View {
        HStack(alignment: .top, spacing: 16) {
            VStack(alignment: .leading, spacing: 8) {
                Text(PaperOperationsCopy.heading)
                    .font(SovereignTheme.Fonts.notoSerif(size: 24))
                    .foregroundStyle(Color.brutalOffWhite)

                Text(PaperOperationsCopy.subtitle)
                    .font(SovereignTheme.Fonts.spaceGrotesk(size: 16))
                    .foregroundStyle(Color.brutalOffWhite)
            }

            Spacer(minLength: 16)
        }
    }
}
