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
