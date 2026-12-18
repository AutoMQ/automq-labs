package main

import (
	"strings"
	"testing"

	"github.com/charmbracelet/x/ansi"
)

func TestOptionGuideOnShortMonochromeTerminal(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	guide := optionGuide{
		Title: "选项详情", WhenLabel: "何时选", EffectLabel: "选中后会怎样",
		KeysHint: "↑/↓ 切换 · Esc 返回", PageHint: "PgUp/PgDn 翻页",
		Entries: []guideEntry{
			{Label: "由本机执行", When: "本机可以访问集群"},
			{Label: "导入管理员返回的结果", When: strings.Repeat("检查文件。", 30), Effect: "继续部署。"},
		},
	}
	screen, offset, page := guide.render(1, 32, 13, -1)
	text := ansi.Strip(screen)
	if !strings.Contains(text, "▾ 导入管理员返回的结果") || strings.Contains(text, "本机可以访问集群") {
		t.Fatalf("expected only the focused option to expand:\n%s", text)
	}
	for _, line := range strings.Split(text, "\n") {
		if ansi.StringWidth(line) > 32 {
			t.Fatalf("wide line: %s", line)
		}
	}
	for range 30 {
		screen, offset, page = guide.render(1, 32, 13, offset+page)
		if strings.Contains(ansi.Strip(screen), "继续部署。") {
			return
		}
	}
	t.Fatal("the end of the explanation was unreachable")
}

func TestSelectRowsIncludesWrappedLabels(t *testing.T) {
	req := request{Title: "Data bucket", Options: []option{
		{Label: "Console-managed Kafka data bucket · Unavailable with Terraform on EC2"},
		{Label: "Enter an existing Kafka data bucket name"},
	}}
	if rows := selectRows(req, 48); rows != 4 {
		t.Fatalf("48-column menu needs four rows, got %d", rows)
	}
	if rows := selectRows(req, 100); rows != 3 {
		t.Fatalf("wide menu needs three rows, got %d", rows)
	}
	req.Options = append(req.Options, make([]option, 12)...)
	if rows := selectRows(req, 48); rows != 9 {
		t.Fatalf("long menus should scroll, got %d rows", rows)
	}
}
