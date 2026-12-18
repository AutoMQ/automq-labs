package main

import (
	"os"
	"strings"

	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"
)

type guideEntry struct {
	Value  string
	Label  string
	When   string
	Effect string
}

type optionGuide struct {
	Title, Intro, WhenLabel, EffectLabel, KeysHint, PageHint string
	Entries                                                  []guideEntry
}

// offset < 0 brings the newly focused entry into view, including its explanation
// when it fits. Explicit page movement can then read the full text on short screens.
func (g *optionGuide) render(focus, width, height, offset int) (string, int, int) {
	width = max(1, min(width, 100))
	selected := lipgloss.NewStyle().Bold(true)
	frame := lipgloss.NewStyle().Width(width)
	if width >= 20 && height >= 9 {
		frame = frame.Border(lipgloss.RoundedBorder()).Padding(0, 1)
	}
	if os.Getenv("NO_COLOR") == "" {
		accent := lipgloss.Color("4")
		selected = selected.Foreground(accent)
		frame = frame.BorderForeground(accent)
	}
	inner := max(1, width-frame.GetHorizontalFrameSize())
	wrap := func(text string, indent int, style lipgloss.Style) []string {
		indent = min(indent, inner-1)
		w := inner - indent
		lines := strings.Split(ansi.Hardwrap(ansi.Wrap(text, w, ""), w, true), "\n")
		for i, line := range lines {
			lines[i] = strings.Repeat(" ", indent) + style.Render(line)
		}
		return lines
	}
	normal := lipgloss.NewStyle()
	heading := normal.Bold(true)
	if os.Getenv("NO_COLOR") == "" {
		heading = heading.Foreground(lipgloss.Color("6"))
	}
	title := heading.Render(ansi.Truncate(g.Title, inner, "…"))
	var lines []string
	current := g.Entries[focus]
	shared := current.When == "" && current.Effect == ""
	if g.Intro != "" && !shared {
		lines = append(lines, wrap(g.Intro, 0, normal)...)
		lines = append(lines, "")
	}
	start, end := 0, 0
	for i, item := range g.Entries {
		mark, style := "▸ ", normal
		if i == focus {
			mark, style, start = "▾ ", selected, len(lines)
		}
		name := wrap(item.Label, 2, style)
		name[0] = style.Render(mark) + strings.TrimLeft(name[0], " ")
		lines = append(lines, name...)
		if i != focus {
			continue
		}
		if shared && g.Intro != "" {
			lines = append(lines, wrap(g.Intro, 4, normal)...)
		}
		for _, section := range []struct{ label, body string }{{g.WhenLabel, item.When}, {g.EffectLabel, item.Effect}} {
			if section.body != "" {
				lines = append(lines, "")
				lines = append(lines, wrap(section.label, 4, heading)...)
				lines = append(lines, wrap(section.body, 4, normal)...)
			}
		}
		end = len(lines)
		if i+1 < len(g.Entries) {
			lines = append(lines, "")
		}
	}
	available := max(1, height-frame.GetVerticalFrameSize()-1)
	footer := strings.Join(wrap(g.KeysHint, 0, normal), "\n")
	if len(lines) > available-lipgloss.Height(footer)-1 {
		footer = strings.Join(wrap(g.KeysHint+" · "+g.PageHint, 0, normal), "\n")
	}
	page := available
	if lipgloss.Height(footer)+1 < available {
		page -= lipgloss.Height(footer) + 1
	} else {
		footer = ""
	}
	if offset < 0 {
		offset = min(start, max(0, end-page))
	}
	offset = max(0, min(offset, len(lines)-page))
	body := title + "\n" + strings.Join(lines[offset:min(len(lines), offset+page)], "\n")
	if footer != "" {
		body += "\n\n" + footer
	}
	return frame.Render(body), offset, page
}
