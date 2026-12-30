//
//  MarkdownText.swift
//  iso-app
//
//  Renders the slice of Markdown the analysis & chat prompts emit — headings,
//  bullet and numbered lists, paragraphs — as SwiftUI text, or as a native
//  selectable UITextView with an "Add to Chat" edit-menu action when
//  `onAddToChat` is supplied.
//

import SwiftUI
import UIKit

struct MarkdownText: View {
    let markdown: String
    /// Base font for paragraphs and list items. Headings scale off it.
    var bodyFont: Font = .body
    /// When non-nil, enables native iOS text selection with an "Add to Chat" menu action.
    var onAddToChat: ((String) -> Void)? = nil

    var body: some View {
        if let onAddToChat {
            SelectableMarkdownTextView(
                attributedText: Self.buildNSAttributedString(from: markdown),
                onAddToChat: onAddToChat
            )
            .frame(maxWidth: .infinity, alignment: .leading)
        } else {
            VStack(alignment: .leading, spacing: 8) {
                ForEach(Array(blocks.enumerated()), id: \.offset) { _, block in
                    switch block {
                    case .heading(let level, let text):
                        inline(text)
                            .font(headingFont(level))
                            .fontWeight(.semibold)
                            .padding(.top, 2)

                    case .bullet(let marker, let text):
                        HStack(alignment: .firstTextBaseline, spacing: 8) {
                            Text(marker)
                                .font(bodyFont)
                                .foregroundColor(.secondary)
                            inline(text)
                                .font(bodyFont)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .padding(.leading, 4)

                    case .paragraph(let text):
                        inline(text)
                            .font(bodyFont)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    // MARK: - SwiftUI Rendering Helpers

    private func inline(_ text: String) -> Text {
        if let attributed = try? AttributedString(
            markdown: text,
            options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        ) {
            return Text(attributed)
        }
        return Text(text)
    }

    private func headingFont(_ level: Int) -> Font {
        switch level {
        case 1: return .title3
        case 2: return .headline
        default: return .subheadline
        }
    }

    // MARK: - NSAttributedString Builder (for native selectable UITextView)

    static func buildNSAttributedString(from markdown: String) -> NSAttributedString {
        let blocks = parseBlocks(markdown)
        let output = NSMutableAttributedString()

        let bodyFont = UIFont.preferredFont(forTextStyle: .body)
        let bodyColor = UIColor.label

        for (index, block) in blocks.enumerated() {
            if index > 0 {
                output.append(NSAttributedString(string: "\n"))
            }

            let paragraphStyle = NSMutableParagraphStyle()
            paragraphStyle.lineSpacing = 3

            switch block {
            case .heading(let level, let text):
                let size: CGFloat = level == 1 ? bodyFont.pointSize + 3 : (level == 2 ? bodyFont.pointSize + 1.5 : bodyFont.pointSize)
                let hFont = UIFont.systemFont(ofSize: size, weight: .semibold)
                paragraphStyle.paragraphSpacingBefore = index == 0 ? 0 : 8
                paragraphStyle.paragraphSpacing = 4
                let attr = inlineAttributed(text, baseFont: hFont, textColor: bodyColor, paragraphStyle: paragraphStyle)
                output.append(attr)

            case .bullet(let marker, let text):
                paragraphStyle.firstLineHeadIndent = 4
                paragraphStyle.headIndent = 18
                paragraphStyle.paragraphSpacing = 4
                let prefix = NSAttributedString(
                    string: "\(marker) ",
                    attributes: [
                        .font: bodyFont,
                        .foregroundColor: UIColor.secondaryLabel,
                        .paragraphStyle: paragraphStyle
                    ]
                )
                output.append(prefix)
                let attr = inlineAttributed(text, baseFont: bodyFont, textColor: bodyColor, paragraphStyle: paragraphStyle)
                output.append(attr)

            case .paragraph(let text):
                paragraphStyle.paragraphSpacing = 6
                let attr = inlineAttributed(text, baseFont: bodyFont, textColor: bodyColor, paragraphStyle: paragraphStyle)
                output.append(attr)
            }
        }

        return output
    }

    private static func inlineAttributed(
        _ text: String,
        baseFont: UIFont,
        textColor: UIColor,
        paragraphStyle: NSParagraphStyle
    ) -> NSAttributedString {
        if let parsed = try? AttributedString(
            markdown: text,
            options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        ) {
            let mutable = NSMutableAttributedString(parsed)
            let fullRange = NSRange(location: 0, length: mutable.length)
            mutable.enumerateAttribute(.font, in: fullRange, options: []) { value, range, _ in
                var traits: UIFontDescriptor.SymbolicTraits = []
                if let existing = value as? UIFont {
                    traits = existing.fontDescriptor.symbolicTraits
                }
                let finalFont: UIFont
                if traits.contains(.traitMonoSpace) {
                    finalFont = UIFont.monospacedSystemFont(ofSize: max(baseFont.pointSize - 1, 12), weight: .regular)
                } else if let desc = baseFont.fontDescriptor.withSymbolicTraits(traits) {
                    finalFont = UIFont(descriptor: desc, size: baseFont.pointSize)
                } else {
                    finalFont = baseFont
                }
                mutable.addAttribute(.font, value: finalFont, range: range)
            }
            mutable.enumerateAttribute(.link, in: fullRange, options: []) { value, range, _ in
                if value == nil {
                    mutable.addAttribute(.foregroundColor, value: textColor, range: range)
                }
            }
            mutable.addAttribute(.paragraphStyle, value: paragraphStyle, range: fullRange)
            return mutable
        }

        return NSAttributedString(
            string: text,
            attributes: [
                .font: baseFont,
                .foregroundColor: textColor,
                .paragraphStyle: paragraphStyle
            ]
        )
    }

    // MARK: - Block Parsing

    private enum Block {
        case heading(level: Int, text: String)
        case bullet(marker: String, text: String)
        case paragraph(String)
    }

    private var blocks: [Block] {
        Self.parseBlocks(markdown)
    }

    private static func parseBlocks(_ markdown: String) -> [Block] {
        var result: [Block] = []
        var paragraph: [String] = []

        func flushParagraph() {
            let joined = paragraph.joined(separator: " ").trimmingCharacters(in: .whitespaces)
            if !joined.isEmpty { result.append(.paragraph(joined)) }
            paragraph = []
        }

        for rawLine in markdown.components(separatedBy: .newlines) {
            let line = rawLine.trimmingCharacters(in: .whitespaces)

            if line.isEmpty {
                flushParagraph()
                continue
            }

            if let (level, text) = Self.heading(in: line) {
                flushParagraph()
                result.append(.heading(level: level, text: text))
                continue
            }

            if let (marker, text) = Self.listItem(in: line) {
                flushParagraph()
                result.append(.bullet(marker: marker, text: text))
                continue
            }

            paragraph.append(line)
        }
        flushParagraph()

        return result
    }

    /// "## Title" → (2, "Title"). Requires the space, so "#hashtag" isn't a heading.
    private static func heading(in line: String) -> (Int, String)? {
        guard line.hasPrefix("#") else { return nil }
        let hashes = line.prefix { $0 == "#" }
        guard hashes.count <= 6 else { return nil }
        let rest = line.dropFirst(hashes.count)
        guard rest.hasPrefix(" ") else { return nil }
        return (hashes.count, rest.trimmingCharacters(in: .whitespaces))
    }

    /// "* item" / "- item" / "1. item" → (marker, text).
    private static func listItem(in line: String) -> (String, String)? {
        for bullet in ["* ", "- ", "+ ", "• "] {
            if line.hasPrefix(bullet) {
                return ("•", String(line.dropFirst(bullet.count)).trimmingCharacters(in: .whitespaces))
            }
        }

        let digits = line.prefix { $0.isNumber }
        guard !digits.isEmpty, digits.count <= 3 else { return nil }
        let rest = line.dropFirst(digits.count)
        guard rest.hasPrefix(". ") || rest.hasPrefix(") ") else { return nil }
        return ("\(digits).", String(rest.dropFirst(2)).trimmingCharacters(in: .whitespaces))
    }
}

// MARK: - Native Selectable UITextView with "Add to Chat" Edit Menu Action

struct SelectableMarkdownTextView: UIViewRepresentable {
    let attributedText: NSAttributedString
    let onAddToChat: (String) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(onAddToChat: onAddToChat)
    }

    func makeUIView(context: Context) -> UITextView {
        let tv = UITextView()
        tv.isEditable = false
        tv.isSelectable = true
        tv.isScrollEnabled = false
        tv.adjustsFontForContentSizeCategory = true
        tv.backgroundColor = .clear
        tv.textContainerInset = .zero
        tv.textContainer.lineFragmentPadding = 0
        tv.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        tv.setContentHuggingPriority(.required, for: .vertical)
        tv.linkTextAttributes = [
            .foregroundColor: UIColor.systemBlue,
            .underlineStyle: NSUnderlineStyle.single.rawValue
        ]
        tv.delegate = context.coordinator
        tv.attributedText = attributedText
        return tv
    }

    func updateUIView(_ uiView: UITextView, context: Context) {
        context.coordinator.onAddToChat = onAddToChat
        if !uiView.attributedText.isEqual(to: attributedText) {
            let previousSelection = uiView.selectedRange
            uiView.attributedText = attributedText
            if previousSelection.location + previousSelection.length <= attributedText.length {
                uiView.selectedRange = previousSelection
            }
        }
    }

    func sizeThatFits(_ proposal: ProposedViewSize, uiView: UITextView, context: Context) -> CGSize? {
        let width = proposal.width ?? 320
        guard width > 0 else { return nil }
        let fitted = uiView.sizeThatFits(CGSize(width: width, height: .greatestFiniteMagnitude))
        return CGSize(width: width, height: ceil(fitted.height))
    }

    final class Coordinator: NSObject, UITextViewDelegate {
        var onAddToChat: (String) -> Void

        init(onAddToChat: @escaping (String) -> Void) {
            self.onAddToChat = onAddToChat
        }

        func textView(
            _ textView: UITextView,
            editMenuForTextIn range: NSRange,
            suggestedActions: [UIMenuElement]
        ) -> UIMenu? {
            guard range.length > 0,
                  let swiftRange = Range(range, in: textView.text ?? "") else {
                return UIMenu(children: suggestedActions)
            }
            let selected = String(textView.text[swiftRange])
                .trimmingCharacters(in: .whitespacesAndNewlines)
            guard !selected.isEmpty else {
                return UIMenu(children: suggestedActions)
            }

            let addToChatAction = UIAction(
                title: "Add to Chat",
                image: UIImage(systemName: "text.bubble")
            ) { [weak self, weak textView] _ in
                textView?.selectedRange = NSRange(location: 0, length: 0)
                DispatchQueue.main.async {
                    self?.onAddToChat(selected)
                }
            }

            return UIMenu(children: [addToChatAction] + suggestedActions)
        }
    }
}

#Preview {
    ScrollView {
        MarkdownText(
            markdown: """
            # Sample Title

            * First bullet with **bold** text.
            * Second bullet.
            """,
            onAddToChat: { _ in }
        )
        .padding()
    }
}
