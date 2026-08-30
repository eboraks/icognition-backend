//
//  MarkdownText.swift
//  iso-app
//
//  Renders the slice of Markdown the analysis prompts actually emit — headings,
//  bullet and numbered lists, paragraphs — as SwiftUI text.
//
//  SwiftUI's own `Text(LocalizedStringKey(markdown))` only handles *inline*
//  markup, so headings and list markers ended up on screen as literal "#" and
//  "*" characters. This walks the source line by line and keeps AttributedString
//  for the inline styling (bold, italic, links) within each line.
//

import SwiftUI

struct MarkdownText: View {
    let markdown: String
    /// Base font for paragraphs and list items. Headings scale off it.
    var bodyFont: Font = .body

    var body: some View {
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

    // MARK: - Rendering helpers

    private func inline(_ text: String) -> Text {
        // Inline-only so a stray "#" or "-" inside the line is left alone.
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

    // MARK: - Parsing

    private enum Block {
        case heading(level: Int, text: String)
        case bullet(marker: String, text: String)
        case paragraph(String)
    }

    /// Splits the source into blocks, merging consecutive plain lines into one
    /// paragraph so wrapped prose doesn't render as a stack of short lines.
    private var blocks: [Block] {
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

        // Numbered: leading digits followed by ". " or ") ".
        let digits = line.prefix { $0.isNumber }
        guard !digits.isEmpty, digits.count <= 3 else { return nil }
        let rest = line.dropFirst(digits.count)
        guard rest.hasPrefix(". ") || rest.hasPrefix(") ") else { return nil }
        return ("\(digits).", String(rest.dropFirst(2)).trimmingCharacters(in: .whitespaces))
    }
}

#Preview {
    ScrollView {
        MarkdownText(markdown: """
        # I'm Proud to Be a Sports Dad

        Joe Nocera reflects on his journey as a "sports dad" supporting his son
        Macklin's dream.

        ## Macklin's Journey

        *   At age 5, Macklin chose **tennis** over other sports.
        *   He switched to an online school to train 4–5 hours daily.

        1. Specialization
        2. Parental involvement
        """)
        .padding()
    }
}
