// The wizard sends one form over stdin and receives its result over stdout.
// The inherited terminal descriptors carry the interactive input and drawing.
package main

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"slices"
	"strconv"
	"strings"
	"unicode"

	tea "charm.land/bubbletea/v2"
	"charm.land/huh/v2"
	"charm.land/lipgloss/v2"
	"github.com/atotto/clipboard"
	"github.com/charmbracelet/x/ansi"
)

type option struct {
	Label string `json:"label"`
	Value string `json:"value"`
}

type request struct {
	Kind          string              `json:"kind"`
	Title         string              `json:"title"`
	Description   string              `json:"description"`
	Note          string              `json:"note"`
	KeyHelp       []string            `json:"keyHelp"`
	KeyHelpTitle  string              `json:"keyHelpTitle"`
	StepKeyCount  int                 `json:"stepKeyCount"`
	NoMatches     string              `json:"noMatches"`
	Placeholder   string              `json:"placeholder"`
	Options       []option            `json:"options"`
	Value         string              `json:"value"`
	Values        []string            `json:"values"`
	Actions       []string            `json:"actions"`
	Count         int                 `json:"count"`
	Validation    string              `json:"validation"`
	Receipt       string              `json:"receipt"`
	Affirmative   string              `json:"affirmative"`
	Negative      string              `json:"negative"`
	Views         map[string][]string `json:"views"`
	ViewHint      string              `json:"viewHint"`
	OptionGuide   *optionGuide        `json:"optionGuide"`
	ErrorCard     *errorCard          `json:"errorCard"`
	ConfirmDialog bool                `json:"confirmDialog"`
}

type errorSection struct {
	Heading string `json:"heading"`
	Summary string `json:"summary"`
	Detail  string `json:"detail"`
}

type errorCard struct {
	Title         string         `json:"title"`
	Sections      []errorSection `json:"sections"`
	ExpandLabel   string         `json:"expandLabel"`
	CollapseLabel string         `json:"collapseLabel"`
	KeysHint      string         `json:"keysHint"`
	FocusHint     string         `json:"focusHint"`
	PageHint      string         `json:"pageHint"`
	PageLabel     string         `json:"pageLabel"`
}

type reply struct {
	Action    string   `json:"action"`
	Value     string   `json:"value"`
	Values    []string `json:"values"`
	Confirmed bool     `json:"confirmed"`
}

const optionIndent = "  "

// A message that redraws the view without sending a key to the active form field.
type viewRefresh struct{}

type stepLayout struct {
	huh.Layout
	currentView func() (string, bool)
	footer      func() string
	errorView   func(int) string
	frame       func(string) string
	formWidth   func(int) int
}

func (l stepLayout) GroupWidth(f *huh.Form, group *huh.Group, width int) int {
	return l.Layout.GroupWidth(f, group, l.formWidth(width))
}

func (l stepLayout) View(form *huh.Form) string {
	if content, open := l.currentView(); open {
		return content
	}
	view := strings.TrimRight(l.Layout.View(form), "\n")
	if footer := l.footer(); footer != "" {
		view += "\n\n" + footer
	}
	if l.frame != nil {
		view = l.frame(view)
	}
	view = "\n" + view
	if card := l.errorView(lipgloss.Height(view)); card != "" {
		return "\n" + card + "\n" + view
	}
	return view
}

func terminalFile(argument string) *os.File {
	fd, err := strconv.ParseUint(argument, 10, 32)
	if err != nil || fd < 3 {
		return nil
	}
	return os.NewFile(uintptr(fd), "terminal")
}

func main() {
	os.Exit(run())
}

func run() int {
	if len(os.Args) == 2 && os.Args[1] == "--supports-inline-error-card" {
		return 0
	}
	if len(os.Args) != 3 {
		return 2
	}
	input := terminalFile(os.Args[1])
	output := terminalFile(os.Args[2])
	if input == nil || output == nil {
		return 2
	}
	defer input.Close()
	defer output.Close()

	var req request
	if err := json.NewDecoder(os.Stdin).Decode(&req); err != nil {
		return 2
	}
	result, err := readForm(req, input, output)
	if errors.Is(err, huh.ErrUserAborted) {
		return 130
	}
	if err != nil {
		return 1
	}
	if err := json.NewEncoder(os.Stdout).Encode(result); err != nil {
		return 1
	}
	return 0
}

// Huh sizes selects in terminal rows, not option count. Reserve space for
// wrapped labels on short menus while keeping long resource lists scrollable.
func selectRows(req request, width int) int {
	rows := lipgloss.Height(lipgloss.Wrap(req.Title, width, ",.-; "))
	available := max(1, width-lipgloss.Width(optionIndent+"> "))
	for _, item := range req.Options {
		rows += lipgloss.Height(lipgloss.Wrap(item.Label, available, ",.-; "))
		if rows >= 9 {
			return 9
		}
	}
	return rows
}

func readForm(req request, input io.Reader, output io.Writer) (reply, error) {
	// Huh always has a cursor. Keep it inactive until navigation, without
	// adding an artificial option to the list, search results or guide.
	unfocused := req.Kind == "select-unfocused"
	if unfocused {
		req.Kind = "select"
	}
	result := reply{Value: req.Value, Values: req.Values}
	options := make([]huh.Option[string], 0, len(req.Options))
	for _, item := range req.Options {
		options = append(options, huh.NewOption(item.Label, item.Value))
	}

	description := req.Note
	if len(req.KeyHelp) == 0 {
		description = req.Description
	}

	listHeight := min(len(options)+1, 9)
	if description != "" {
		listHeight = min(listHeight+3, 9)
	}
	var field huh.Field
	var password *huh.Input
	rejectedPaste := false
	switch req.Kind {
	case "select":
		if len(options) == 0 {
			return reply{}, errors.New("a select field needs options")
		}
		field = huh.NewSelect[string]().Title(req.Title).Description(description).
			Options(options...).Value(&result.Value).Height(listHeight)
	case "multi":
		if len(options) == 0 {
			return reply{}, errors.New("a multiselect field needs options")
		}
		field = huh.NewMultiSelect[string]().Title(req.Title).Description(description).
			Options(options...).Value(&result.Values).Height(listHeight).Limit(req.Count).
			Validate(func(values []string) error {
				if len(values) == 0 || req.Count > 0 && len(values) != req.Count {
					return errors.New(req.Validation)
				}
				return nil
			})
	case "input", "password":
		entry := huh.NewInput().Title(req.Title).Description(description).
			Prompt(optionIndent + "> ").Placeholder(req.Placeholder).CharLimit(0).Value(&result.Value)
		if req.Kind == "password" {
			password = entry.EchoMode(huh.EchoModeNone).Validate(func(string) error {
				if rejectedPaste {
					return errors.New(req.Validation)
				}
				return nil
			})
		}
		field = entry
	case "confirm":
		field = huh.NewConfirm().Title(req.Title).Description(description).
			Affirmative(req.Affirmative).Negative(req.Negative).Value(&result.Confirmed)
	default:
		return reply{}, errors.New("unknown form type")
	}

	search, canSearch := field.(interface {
		GetFiltering() bool
		Hovered() (string, bool)
	})
	activeView := ""
	guideIndex := 0
	offset := 0
	pageSize := 1
	width, height := 80, 24
	formWidth := func(width int) int {
		if req.ConfirmDialog && width >= 44 {
			return min(width, 88) - 4
		}
		return width
	}
	errorFocus, expandedSection := -1, -1
	errorOffset, errorPageSize := 0, 1
	var errorStops []int
	if req.ErrorCard != nil {
		for index, section := range req.ErrorCard.Sections {
			if section.Detail != "" {
				errorStops = append(errorStops, index)
			}
		}
	}
	shortcuts := map[string]string{"f2": "summary", "f3": "options", "ctrl+l": "docs"}
	filter := func(_ tea.Model, message tea.Msg) tea.Msg {
		switch msg := message.(type) {
		case tea.WindowSizeMsg:
			width, height = max(1, msg.Width), max(1, msg.Height)
			if req.Kind == "select" && description == "" {
				field.WithHeight(selectRows(req, formWidth(width)))
			}
			if activeView == "options" && req.OptionGuide != nil {
				offset = -1
			}
		case tea.KeyPressMsg:
			key := msg.String()
			if card := req.ErrorCard; card != nil && activeView == "" && key != "ctrl+c" {
				switch {
				case key == "tab" || key == "shift+tab":
					if len(errorStops) == 0 {
						break
					}
					direction := 1
					if key == "shift+tab" {
						direction = -1
					}
					// The form itself is one stop in the focus cycle.
					count := len(errorStops) + 1
					current := slices.Index(errorStops, errorFocus) + 1
					next := (current + direction + count) % count
					if next == 0 {
						errorFocus, expandedSection = -1, -1
					} else {
						errorFocus = errorStops[next-1]
					}
					return viewRefresh{}
				case errorFocus >= 0:
					switch key {
					case "esc":
						errorFocus, expandedSection = -1, -1
					case "enter", "space":
						if card.Sections[errorFocus].Detail != "" {
							if expandedSection == errorFocus {
								expandedSection = -1
							} else {
								expandedSection, errorOffset = errorFocus, 0
							}
						}
					case "up", "down", "pgup", "pgdown":
						if errorFocus == expandedSection {
							switch key {
							case "up":
								errorOffset--
							case "down":
								errorOffset++
							case "pgup":
								errorOffset -= errorPageSize
							case "pgdown":
								errorOffset += errorPageSize
							}
						}
					}
					return viewRefresh{}
				}
			}
			name := shortcuts[key]
			if len(req.Views[name]) > 0 {
				if activeView == name {
					activeView = ""
				} else {
					activeView, offset = name, 0
					if name == "options" && req.OptionGuide != nil && len(req.OptionGuide.Entries) > 0 {
						guideIndex, offset = 0, -1
						if canSearch {
							if value, ok := search.Hovered(); ok {
								for i, item := range req.OptionGuide.Entries {
									if item.Value == value {
										guideIndex = i
										break
									}
								}
							}
						}
					}
				}
				return viewRefresh{}
			}
			if activeView != "" && key != "ctrl+c" {
				if activeView == "options" && req.OptionGuide != nil && len(req.OptionGuide.Entries) > 0 && (key == "up" || key == "down") {
					if key == "up" {
						guideIndex = max(0, guideIndex-1)
					} else {
						guideIndex = min(len(req.OptionGuide.Entries)-1, guideIndex+1)
					}
					offset = -1
					return viewRefresh{}
				}
				switch key {
				case "esc", "enter":
					activeView = ""
				case "down":
					offset++
				case "up":
					offset--
				case "pgdown":
					offset += pageSize
				case "pgup":
					offset = max(0, offset-pageSize)
				}
				return viewRefresh{}
			}
		case tea.PasteMsg:
			if activeView != "" || errorFocus >= 0 {
				return nil
			}
		}
		filtering := canSearch && search.GetFiltering()
		if press, ok := message.(tea.KeyPressMsg); ok && press.String() == "ctrl+v" && (filtering || password != nil) {
			// Use the same validation for the explicit clipboard shortcut and terminal paste.
			if content, err := clipboard.ReadAll(); err == nil {
				message = tea.PasteMsg{Content: content}
			} else {
				return tea.KeyPressMsg{Code: tea.KeyExtended}
			}
		}
		if paste, ok := message.(tea.PasteMsg); ok {
			if filtering {
				// Huh recalculates matches only on key presses. Apply the paste to the
				// search field, then refresh it without interpreting pasted text as keys.
				field.Update(paste)
				return tea.KeyPressMsg{Code: tea.KeyExtended}
			}
			if password != nil {
				rejectedPaste = strings.IndexFunc(paste.Content, unicode.IsControl) >= 0
				if rejectedPaste {
					password.Description(description + "\n" + req.Validation)
				} else {
					password.Description(description + "\n" + req.Receipt)
					password.Update(paste)
				}
				return tea.KeyPressMsg{Code: tea.KeyExtended}
			}
		}
		press, ok := message.(tea.KeyPressMsg)
		if !ok {
			return message
		}
		key := press.String()
		if filtering {
			// Huh can move the cursor to -1 when the search has no matches.
			if _, matched := search.Hovered(); !matched {
				switch key {
				case "up", "down", "left", "right", "ctrl+p", "ctrl+n", "ctrl+j", "ctrl+k", "ctrl+u", "ctrl+d":
					return nil
				}
			}
			return message
		}
		if password != nil {
			if press.Text != "" || key == "backspace" || key == "ctrl+u" {
				rejectedPaste = false
				password.Description(description)
			} else if key == "enter" || key == "tab" {
				password.Description(description)
			}
		}
		if key == "esc" || slices.Contains(req.Actions, key) {
			result.Action = key
			return tea.QuitMsg{}
		}
		if unfocused {
			switch key {
			case "enter", "tab", "shift+tab":
				return nil
			case "down", "j", "ctrl+j", "ctrl+n":
				// Huh's internal cursor is already on the first item.
				unfocused = false
				return viewRefresh{}
			case "up", "k", "ctrl+k", "ctrl+p", "home", "g", "end", "G", "ctrl+u", "ctrl+d", "/":
				// Up wraps from the first item to the last. Search uses Huh's
				// own filtered cursor and preserves the original option values.
				unfocused = false
			}
		}
		if req.Kind == "multi" && canSearch && (key == "enter" || key == "space") {
			if value, ok := search.Hovered(); ok && slices.Contains(req.Actions, value) {
				result.Action = value
				return tea.QuitMsg{}
			}
		}
		return message
	}
	form := huh.NewForm(huh.NewGroup(field)).
		WithProgramOptions(tea.WithFilter(filter)).
		WithInput(input).WithOutput(output).WithShowHelp(false).
		WithLayout(stepLayout{Layout: huh.LayoutDefault, formWidth: formWidth, currentView: func() (string, bool) {
			// Bubble Tea renders one last view when an action leaves the form.
			if result.Action != "" && req.ErrorCard != nil {
				return "", true
			}
			if activeView == "" {
				return "", false
			}
			var view string
			if activeView == "options" && req.OptionGuide != nil && len(req.OptionGuide.Entries) > 0 {
				view, offset, pageSize = req.OptionGuide.render(guideIndex, width, height, offset)
			} else {
				view, offset, pageSize = renderStepView(req.Views[activeView], req.ViewHint, width, height, offset)
			}
			return view, true
		}, footer: func() string {
			var lines []string
			if canSearch && search.GetFiltering() && req.NoMatches != "" {
				if _, matched := search.Hovered(); !matched {
					lines = append(lines, ansi.Wrap(req.NoMatches, width, ""))
				}
			}
			if len(req.KeyHelp) > 0 {
				lines = append(lines, shortcutFooter(req.KeyHelpTitle, req.KeyHelp, req.StepKeyCount, formWidth(width)))
			}
			return strings.Join(lines, "\n\n")
		}, errorView: func(formHeight int) string {
			if req.ErrorCard == nil {
				return ""
			}
			var card string
			card, errorOffset, errorPageSize = renderErrorCard(req.ErrorCard, errorFocus, expandedSection, width, height-formHeight, errorOffset)
			return card
		}, frame: func(body string) string {
			if !req.ConfirmDialog || width < 44 {
				return body
			}
			return lipgloss.NewStyle().Border(lipgloss.RoundedBorder()).
				BorderForeground(lipgloss.Color("3")).Padding(1, 1).
				Width(min(width, 88)).Render(body)
		}}).
		WithTheme(huh.ThemeFunc(func(dark bool) *huh.Styles {
			styles := wizardTheme(dark)
			if unfocused {
				field := &styles.Focused
				field.SelectedOption = field.UnselectedOption
				field.SelectSelector = field.SelectSelector.SetString(optionIndent + "  ")
			}
			return styles
		}))
	err := form.Run()
	return result, err
}

func renderErrorCard(card *errorCard, focus, expanded, width, height, offset int) (string, int, int) {
	width = min(width, 104)
	frame := lipgloss.NewStyle().Width(width)
	if width >= 12 && height >= 9 {
		frame = frame.Border(lipgloss.RoundedBorder())
	}
	contentWidth := max(1, width-frame.GetHorizontalFrameSize())
	bodyWidth := max(1, contentWidth-4)
	wrapBody := func(text string) string {
		return lipgloss.NewStyle().MarginLeft(min(2, contentWidth-1)).
			Render(ansi.Hardwrap(ansi.Wrap(text, bodyWidth, ""), bodyWidth, true))
	}
	bar := lipgloss.NewStyle().Width(contentWidth).Bold(true)
	if os.Getenv("NO_COLOR") == "" {
		bar = bar.Foreground(lipgloss.Color("235")).Background(lipgloss.Color("254"))
	}
	title := lipgloss.NewStyle().Bold(true).Reverse(true).Foreground(lipgloss.Color("1")).
		Render(ansi.Truncate(" ! "+card.Title+" ", contentWidth, "…"))
	var sections []string
	for index, section := range card.Sections {
		label := " " + section.Heading
		if focus == index {
			label = " ▶ " + section.Heading
		}
		control := ""
		if section.Detail != "" {
			control = card.ExpandLabel
			if expanded == index {
				control = card.CollapseLabel
			}
		}
		padding := contentWidth - ansi.StringWidth(control) - 1
		if padding < 5 {
			control, padding = "", contentWidth
		}
		label = ansi.Truncate(label, padding, "…")
		row := label + strings.Repeat(" ", max(0, padding-ansi.StringWidth(label))) + control
		style := bar
		if focus == index {
			style = style.Reverse(true)
		}
		sections = append(sections, style.Render(row)+"\n"+wrapBody(section.Summary))
	}
	hint := card.KeysHint
	if focus < 0 {
		hint = card.FocusHint
	}
	hint = ansi.Wrap(hint, width, "")
	base := title + "\n\n" + strings.Join(sections, "\n")
	pageSize := max(1, height-lipgloss.Height(base)-frame.GetVerticalFrameSize()-lipgloss.Height(hint)-2)
	if expanded >= 0 {
		lines := strings.Split(ansi.Hardwrap(ansi.Wrap(card.Sections[expanded].Detail, bodyWidth, ""), bodyWidth, true), "\n")
		page := ""
		if len(lines) > pageSize && focus == expanded {
			hint += "\n" + ansi.Wrap(card.PageHint, width, "")
			pageSize = max(1, pageSize-1-lipgloss.Height(ansi.Wrap(card.PageHint, width, "")))
		}
		offset = min(max(0, offset), (len(lines)-1)/pageSize*pageSize)
		if len(lines) > pageSize {
			page = strings.NewReplacer("{page}", strconv.Itoa(offset/pageSize+1),
				"{pages}", strconv.Itoa((len(lines)+pageSize-1)/pageSize)).Replace(card.PageLabel)
		}
		visible := lines[offset:min(len(lines), offset+pageSize)]
		sections[expanded] += "\n\n" + wrapBody(strings.Join(visible, "\n"))
		if page != "" {
			sections[expanded] += strings.Repeat("\n", pageSize-len(visible))
			sections[expanded] += "\n" + lipgloss.NewStyle().Width(contentWidth).Align(lipgloss.Right).Render(page)
		}
	}
	return frame.Render(title+"\n\n"+strings.Join(sections, "\n")) + "\n" + hint, offset, pageSize
}

func renderStepView(view []string, hint string, width, height, offset int) (string, int, int) {
	width = min(width, 112)
	accent := lipgloss.Color("4")
	frame := lipgloss.NewStyle().Width(width)
	gap := ""
	if width >= 8 && height >= 8 {
		frame = frame.Border(lipgloss.RoundedBorder()).BorderForeground(accent).Padding(0, 1)
		gap = "\n"
	}
	contentWidth := width - frame.GetHorizontalFrameSize()
	title := ansi.Truncate(view[0], contentWidth, "…")
	lines := strings.Split(ansi.Wrap(strings.Join(view[1:], "\n"), contentWidth, ""), "\n")
	footer := ansi.Wrap(hint, contentWidth, "")
	footerHeight := lipgloss.Height(footer) + 1
	available := height - len(gap) - frame.GetVerticalFrameSize() - 1
	pageSize := max(1, available)
	if footer != "" && footerHeight < available {
		pageSize -= footerHeight
	} else {
		footer = ""
	}
	offset = min(max(0, offset), max(0, len(lines)-pageSize))
	content := lipgloss.NewStyle().Bold(true).Foreground(accent).Render(title) + "\n" +
		strings.Join(lines[offset:min(offset+pageSize, len(lines))], "\n")
	if footer != "" {
		content += "\n\n" + footer
	}
	return gap + frame.Render(content), offset, pageSize
}

// Step shortcuts start their own line. Keep each key beside its action when wrapping.
func shortcutFooter(title string, bindings []string, stepKeyCount, width int) string {
	secondary := lipgloss.NewStyle()
	if os.Getenv("NO_COLOR") == "" {
		secondary = secondary.Faint(true)
	}
	var lines []string
	indent := ""
	if titleWidth := ansi.StringWidth(title) + 2; titleWidth <= width/3 {
		indent = strings.Repeat(" ", titleWidth)
	}
	line, separator := secondary.Render(title), "  "
	for index, binding := range bindings {
		// Python sends each binding as "[key] action".
		if key, label, ok := strings.Cut(binding, "] "); ok {
			binding = key + "] " + secondary.Render(label)
		}
		if (index > 0 && index == len(bindings)-stepKeyCount) || ansi.StringWidth(line+separator+binding) > width {
			lines = append(lines, ansi.Wrap(line, width, ""))
			line, separator = indent, ""
			if ansi.StringWidth(line+binding) > width {
				line = ""
			}
		}
		line += separator + binding
		separator = secondary.Render(" · ")
	}
	lines = append(lines, ansi.Wrap(line, width, ""))
	return strings.Join(lines, "\n")
}

// Use terminal foreground for prose and values. Mark focus and selection by
// position and shape as well as emphasis, including in monochrome terminals.
func wizardTheme(dark bool) *huh.Styles {
	styles := huh.ThemeBase16(dark)
	field := &styles.Focused
	accent := lipgloss.Color("4")
	field.Base = lipgloss.NewStyle()
	styles.Blurred.Base = field.Base
	field.Title = field.Title.Foreground(lipgloss.Color("6")).Bold(true)
	field.Description = field.Description.UnsetForeground()
	field.Option = field.Option.UnsetForeground()
	field.SelectedOption = field.SelectedOption.Foreground(accent).Bold(true)
	field.UnselectedOption = field.UnselectedOption.UnsetForeground()
	field.SelectSelector = field.SelectSelector.SetString(optionIndent + "> ").Foreground(accent).Bold(true)
	field.MultiSelectSelector = field.MultiSelectSelector.SetString(optionIndent + "> ").Foreground(accent).Bold(true)
	field.SelectedPrefix = field.SelectedPrefix.UnsetForeground().SetString("[x] ")
	field.TextInput.Prompt = field.TextInput.Prompt.Foreground(accent)
	field.BlurredButton = field.BlurredButton.UnsetForeground().UnsetBackground()
	field.FocusedButton = field.FocusedButton.UnsetForeground().UnsetBackground().Reverse(true).Bold(true)
	if os.Getenv("NO_COLOR") != "" {
		field.FocusedButton = field.FocusedButton.Underline(true)
	}
	return styles
}
