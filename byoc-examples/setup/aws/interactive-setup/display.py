"""Rich presentation; literal output preserves commands, IDs and policies."""
from contextlib import contextmanager
import re
from time import monotonic
from i18n import tr
try:
    from rich import box
    from rich.cells import cell_len
    from rich.console import Console
    from rich.console import Group
    from rich.live import Live
    from rich.padding import Padding
    from rich.panel import Panel
    from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
    from rich.rule import Rule
    from rich.table import Table
    from rich.text import Text
except ImportError:
    raise SystemExit(tr('Install the dependencies listed in the interactive setup requirements.txt.')) from None


OVERVIEW_URL = 'https://docs.automq.com/automq/what-is-automq/overview'


class ErrorInput:
    """Keep the error panel and the current input in one live terminal region."""

    def __init__(self, display, notice, prompt_text):
        self.display = display
        self.notice = notice
        self.prompt_text = prompt_text
        self.focusable = [index for index, section in enumerate(notice['sections']) if section['detail']]
        self.focus = None
        self.expanded = None
        self.offset = 0
        self.page_size = 1
        self.message = ''
        self.draft = ''
        self.live = Live(console=display.console, screen=False, transient=True, auto_refresh=False,
                         redirect_stdout=False, redirect_stderr=False)

    def __enter__(self):
        self.display.console.print()
        self.live.update(self.render())
        self.live.start(refresh=True)
        return self

    def __exit__(self, *exc):
        self.live.stop()

    def set_message(self, text):
        self.message = text
        self.live.update(self.render(), refresh=True)

    def set_draft(self, text):
        self.draft = text
        self.live.update(self.render(), refresh=True)

    def handle(self, key):
        if key in ('\t', '\x1b[Z'):
            stops = [None, *self.focusable]
            direction = 1 if key == '\t' else -1
            self.focus = stops[(stops.index(self.focus) + direction) % len(stops)]
            if self.focus is None:
                self.expanded = None
        elif self.focus is None:
            return False
        elif key == '\x1b':
            self.focus = self.expanded = None
        elif key in ('\r', '\n', ' '):
            self.expanded = None if self.expanded == self.focus else self.focus
            self.offset = 0
        elif self.expanded is not None and self.expanded == self.focus:
            if key in ('\x1b[A', '\x1bOA'):
                self.offset -= 1
            elif key in ('\x1b[B', '\x1bOB'):
                self.offset += 1
            elif key == '\x1b[5~':
                self.offset -= self.page_size
            elif key == '\x1b[6~':
                self.offset += self.page_size
            else:
                return True
        else:
            return True
        self.live.update(self.render(), refresh=True)
        return True

    def render(self):
        hint = self.notice['focusHint'] if self.focus is None else self.notice['keysHint']
        footer = ([Text(hint, style=self.display.supplementary_style), Text()] if self.focusable else [])
        footer.append(Text(self.prompt_text))
        if self.message:
            footer.append(Text(self.message))
        footer.extend((Text(), Text('> ' + self.draft)))
        panel = self.display._error_panel(self.notice, expandable=True, focus=self.focus)
        if self.expanded is not None:
            console = self.display.console
            width = max(1, min(console.width, 104) - 5)
            text = self.notice['sections'][self.expanded]['detail']
            lines = Text(text).wrap(console, width, overflow='fold')
            height = console.height - len(console.render_lines(Group(panel, *footer)))
            self.page_size = max(1, height - 1)
            if len(lines) > self.page_size:
                page_hint = Text(self.notice['pageHint'], style=self.display.supplementary_style)
                footer.insert(1, page_hint)
                self.page_size = max(1, self.page_size - len(console.render_lines(page_hint)) - 1)
            last_page = max(0, (len(lines) - 1) // self.page_size)
            self.offset = min(max(0, self.offset), last_page * self.page_size)
            current = lines[self.offset:self.offset + self.page_size]
            detail = Text('\n').join(current)
            if len(lines) > self.page_size:
                page = self.offset // self.page_size + 1
                label = self.notice['pageLabel'].format(page=page, pages=last_page + 1)
                detail = Group(detail, Text(label, justify='right', style=self.display.supplementary_style))
            panel = self.display._error_panel(self.notice, expandable=True, focus=self.focus,
                                              expanded=self.expanded, detail=detail)
        return Group(panel, *footer)


class Display:
    def __init__(self, console=None):
        self.console = console or Console(markup=False, highlight=False)
        if self.console.no_color:
            # Rich otherwise keeps bold and dim ANSI sequences in NO_COLOR mode.
            self.console = Console(file=self.console.file, width=self.console.width, height=self.console.height,
                                   force_terminal=self.console.is_terminal, color_system=None,
                                   markup=False, highlight=False, no_color=True)
        self.progress = None
        self.depth = 0

    @property
    def interactive(self):
        return self.console.is_terminal and not self.console.is_dumb_terminal

    @contextmanager
    def live_line(self, render):
        """Refresh a single transient terminal row, including during blocking reads."""
        with Live(get_renderable=lambda: Text(render(), no_wrap=True, overflow='ellipsis'),
                  console=self.console, transient=True, refresh_per_second=1,
                  redirect_stdout=False, redirect_stderr=False) as line:
            line.refresh()
            yield

    @property
    def supplementary_style(self):
        return 'dim' if self.interactive and not self.console.no_color else None

    def introduction(self):
        compact = self.console.width < 80
        write = self.console.print

        def section(title):
            write()
            write(Text(title, style='bold blue'))

        def option(title, *details):
            self.bullet(title, style='bold cyan')
            for detail in details:
                self._hanging(detail, '  ')

        write(Text(tr('AutoMQ AWS setup wizard'), style='bold blue'))
        self.prose(tr('Deploy an Apache Kafka-compatible AutoMQ cluster in your AWS account.'))
        section(tr('How it works'))
        self.prose(tr('Configure → Review → Terraform files') if compact else
                   tr('Configure → Review plan → Generate Terraform files'))
        self.prose(tr('Use the recommendations to choose the architecture, network, size and storage.'))
        section(tr('Deployment options'))
        option(tr('Export Terraform · No AWS access needed') if compact else tr('Export Terraform files · No AWS access needed'),
               tr('Give the files, permission list and instructions to an administrator, or deploy with AWS permissions.'))
        write()
        option(tr('Wizard deploys · AWS access required') if compact else tr('Let the wizard deploy · AWS access required'),
               tr('For supported setups, confirm before the wizard runs Terraform locally.') if compact else
               tr('For supported setups, the wizard runs Terraform locally after you confirm deployment.'))
        write()
        self.prose(tr('New to AutoMQ? Explore the components.') if compact else
                   tr('New to AutoMQ? Learn what each component does.'))
        self.console.out(Text(OVERVIEW_URL, style='blue underline'))
        if not compact:
            write()

    def start_prompt(self, text):
        self.console.print(Text('→ ' + text + ' ', style='bold green'), end='')

    def _prose_text(self, text, style, *, indent=0):
        # Rich wraps at spaces. In Chinese that often leaves an English product
        # name alone on a line. Allow breaks between Chinese characters too.
        width = max(1, self.console.width - indent)
        if not re.search(r'[\u4e00-\u9fff]', text):
            return Text(text, style=style)
        lines = []
        for paragraph in text.split('\n'):
            line, size = '', 0
            for token in re.findall(r'(?:[!-~]+|.)[，。；：、？！）」]*', paragraph):
                cells = cell_len(token)
                if size and size + cells > width:
                    lines.append(line.rstrip())
                    line, size = '', 0
                    if token.isspace():
                        continue
                line += token
                size += cells
            lines.append(line)
        return Text('\n'.join(lines), style=style)

    def _hanging(self, text, marker, style=None):
        indent = cell_len(marker)
        accent = {'! ': 'bold yellow', '→ ': 'bold green'}.get(marker, 'bold cyan')
        body = (self._prose_text(text, style, indent=indent) if style else
                self._labelled(text, indent=indent, accent=accent))
        width = max(1, self.console.width - indent)
        rows = [body] if '\n' not in body.plain and body.cell_len <= width else body.wrap(self.console, width)
        for index, part in enumerate(rows):
            prefix = ' ' * indent if index else marker
            self.console.print(Text.assemble((prefix, accent), part), soft_wrap=True)

    def bullet(self, text, *, style=None):
        self._hanging(text, '• ', style)

    def prose(self, value):
        text = str(value)
        if text.startswith('  ') and '\n' not in text:
            self._hanging(text[2:], '  ')
        elif text.startswith(('• ', '! ', '→ ')):
            for line in text.splitlines():
                if line.startswith(('• ', '! ', '→ ')):
                    self._hanging(line[2:], line[:2])
                else:
                    self._hanging(line, '  ')
        else:
            self.console.print(self._labelled(text))

    def _labelled(self, text, *, indent=0, accent='bold cyan'):
        # Keep commands and raw output out of this path. Emphasize short field
        # names only, never entire paragraphs or the value after the separator.
        result = self._prose_text(text, self._status_style(text), indent=indent)
        if not result.style:
            match = re.match(r'^([^\n:：]{1,32}?)(?: · |: |：)', result.plain)
            if match:
                result.stylize(accent, 0, match.end(1))
        return result

    @staticmethod
    def _status_style(text):
        clean = text.lstrip()
        style = None
        if clean.startswith(('ERROR:', 'Stopped:', '错误：', '已停止：')):
            style = 'bold red'
        elif clean.startswith(('PASS:', 'Done:', '已通过：', '已完成：')):
            style = 'green'
        elif clean.startswith(('Current:', 'Current/default:', '当前选择：', '当前值或默认值：')):
            style = 'cyan'
        elif clean.startswith(('Selected: ', '已选：')):
            style = 'bold green'
        return style

    def __call__(self, value):
        text = str(value)
        # out() adds no wrapping, markup, borders or line numbers to copyable data.
        self.console.out(text, style=self._status_style(text), highlight=False)

    def heading(self, title, step=False):
        self.console.print()
        number, separator, label = title.partition(' | ')
        if self.interactive and step and separator:
            self.console.print(Text(f'{number} · {label}', style='bold blue'))
        else:
            self.console.print(Text(title, style='bold blue' if step else 'bold cyan'))

    def result_heading(self, title):
        if not self.interactive:
            self.heading(title)
            return
        self.console.print()
        self.console.print(Rule(Text(title, style='bold blue'), align='left', style='blue'),
                           width=min(self.console.width, 72))

    def label(self, text):
        self.console.print(self._prose_text(text, 'bold cyan'))

    def notice_heading(self, title, kind):
        marker, style = {
            'error': ('!', 'bold red reverse'),
            'reason': ('•', 'bold'),
            'recovery': ('→', 'bold green'),
            'details': ('›', 'bold'),
        }[kind]
        self.console.print()
        self.console.print(Text(f'{marker} {title}', style=style))

    def error_card(self, notice, *, expandable):
        self.console.print()
        self.console.print(self._error_panel(notice, expandable=expandable))
        if expandable and any(section['detail'] for section in notice['sections']):
            self.console.print(Text(notice['focusHint'], style=self.supplementary_style))

    def error_input(self, notice, prompt_text):
        return ErrorInput(self, notice, prompt_text)

    def _error_panel(self, notice, *, expandable, focus=None, expanded=None, detail=None, show_controls=True):
        width = min(self.console.width, 104)
        rows = []
        for index, section in enumerate(notice['sections']):
            if index:
                rows.append(Text('─' * max(1, width - 2), style='dim'))
            bar = Table.grid(expand=True, padding=(0, 1))
            bar.add_column(ratio=1)
            bar.add_column(justify='right')
            style = 'bold'
            if self.interactive and not self.console.no_color:
                style += ' color(235) on color(254)'
            heading = section['heading']
            if focus == index:
                heading = '▶ ' + heading
                style += ' reverse'
            control = ''
            if expandable and show_controls and section['detail']:
                control = notice['collapseLabel'] if expanded == index else notice['expandLabel']
            bar.add_row(Text(heading), Text(control), style=style)
            rows.append(bar)
            rows.append(Padding(self._prose_text(section['summary'], None, indent=self.console.width - width + 5), (0, 1, 0, 2)))
            if not expandable and section['plainDetail']:
                rows.append(Padding(self._prose_text(section['plainDetail'], None, indent=self.console.width - width + 5), (0, 1, 0, 2)))
            elif expanded == index:
                rows.append(Padding(detail, (1, 1, 0, 2)))
        return Panel(
            Group(Text(' ! ' + notice['title'] + ' ', style='bold red reverse'), Text(), *rows),
            width=width, padding=0, box=box.ROUNDED if self.interactive else box.ASCII,
        )

    def step_overview(self, title, text, *, supplementary=False):
        self.console.print()
        self.console.print(Text(title, style='bold cyan'))
        if text.startswith('• '):
            self.prose(text)
        else:
            self.console.print(self._prose_text(text, self.supplementary_style if supplementary else None))
        self.console.print()

    def shortcut_hint(self, title, bindings):
        style = self.supplementary_style
        text = Text.assemble((title, style))
        for index, (key, label) in enumerate(bindings):
            if index:
                text.append(' · ', style)
            text.append(f'{key} ')
            text.append(label, style)
        self.console.print(text)

    def form_prompt(self, text):
        self.console.print(self._prose_text(text, 'bold cyan'))

    def step_view(self, title, lines):
        self.console.print()
        self.console.print(Panel(
            Text('\n').join(self._labelled(line, indent=max(self.console.width - 112, 0) + 4)
                            for line in lines), title=Text(title, style='bold blue'), title_align='left',
            box=box.ROUNDED, border_style='blue', width=min(self.console.width, 112),
        ))
        self.console.print()

    def menu(self, rows):
        if not self.interactive:
            for key, label in rows:
                self(f'{key}. {label}')
            return
        table = Table.grid(padding=(0, 1))
        table.add_column(justify='right', no_wrap=True)
        table.add_column(overflow='fold')
        for key, label in rows:
            item = self._prose_text(label, None, indent=6)
            if self.interactive and not self.console.no_color:
                item.highlight_words(['推荐', 'Recommended', 'recommended'], style='bold green')
            table.add_row(Text(f'{key}.', style='bold blue'), item)
        if table.row_count:
            self.console.print()
            self.console.print(Padding(table, (0, 0, 0, 2)))

    def actions(self, lines):
        if not self.interactive:
            for line in lines:
                self(line)
            return
        actions = []
        for line in lines:
            key, separator, label = line.partition('. ')
            actions.append(Text.assemble((key + separator, 'bold blue'), label))
        self.console.print(Text('   ').join(actions))

    @contextmanager
    def discovery(self, label):
        # The full read/check history stays in diagnostics. A fast list call
        # should not leave one or two permanent terminal rows per API.
        if self.interactive and self.console.is_interactive and not self.depth:
            with self.operation(label, transient=True):
                yield
        else:
            try:
                yield
            except BaseException:
                self.prose(tr('Read failed: {0}', label))
                raise

    @contextmanager
    def operation(self, label, interval=10, *, transient=False):
        if not self.interactive:
            from progress import operation
            # A plain callback retains periodic log feedback without an animation.
            with operation(lambda text: self(text), label, interval):
                yield
            return
        started = monotonic()
        if self.depth == 0:
            self.progress = Progress(SpinnerColumn(style='blue'), TextColumn('{task.description}'),
                                     TimeElapsedColumn(), console=self.console,
                                     transient=True, refresh_per_second=8)
            self.progress.start()
        self.depth += 1
        task = self.progress.add_task(Text(tr('In progress: {0}', label)), total=None)
        outcome = 'Done'
        try:
            yield
        except BaseException:
            outcome = 'Stopped'
            raise
        finally:
            self.depth -= 1
            if self.depth:
                self.progress.remove_task(task)
            else:
                # Rich measures the final frame on stop. Removing the last
                # row first leaves it with zero lines to clear on the terminal.
                self.progress.stop()
                self.progress = None
            if not transient or outcome != 'Done':
                self.prose(tr('{0}: {1} ({2:.1f}s)', tr(outcome), label, monotonic() - started))
