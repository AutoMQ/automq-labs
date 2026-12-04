"""Rich presentation; literal output preserves commands, IDs and policies."""
from contextlib import contextmanager
from time import monotonic
from i18n import tr
try:
    from rich import box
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


OVERVIEW_URL = 'https://docs.automq.com/automq-cloud/overview/what-is-automq-cloud'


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
        self.console.print()
        self.console.print(Text(tr('AutoMQ BYOC setup on AWS'), style='bold blue'))
        self.console.print(Text(tr('The wizard generates IAM policies and deployment files for your selected AWS environment and AutoMQ configuration.')))
        self.console.print()
        self.console.print(Text(tr('Configuration · Generate IAM policies and deployment files'), style='bold'))
        for line in (
            tr('Control plane IAM policies. The AWS permissions AutoMQ Console needs to create and manage Kafka clusters.'),
            tr('Data plane IAM policies. The AWS permissions Kafka needs to read and write S3 data and access the selected AWS services.'),
            tr('Two deployment formats. The AWS CLI version provides scripts. The Terraform version provides Terraform configuration and commands. Use either version for this deployment.'),
        ):
            self.console.print(Text('• ' + line))
        self.console.print(Text(tr('Share either set of IAM policy JSON files with your AWS administrator to request access. The wizard uses separate read-only permissions from this machine’s AWS identity to list and check resources.')))
        self.console.print()
        self.console.print(Text(tr('Deployment · Run locally or hand off'), style='bold'))
        self.console.print(Text(tr('Use the generated files to prepare AWS permissions, install AutoMQ Console if needed, and submit the Kafka creation request through AutoMQ Console OpenAPI.')))
        for line in (
            tr('Run locally. If this machine can reach the target and has the required permissions, the wizard can prepare IAM roles and deploy AutoMQ. You can also continue with roles already prepared for this deployment.'),
            tr('Hand off. Give the deployment files and commands to a colleague with the required permissions, or run them from a machine with the required access.'),
        ):
            self.console.print(Text('• ' + line))
        self.console.print()
        self.console.print(Text.assemble(
            ('AutoMQ Cloud', 'bold'), '\n',
            ('  │  ', 'blue'), tr('Create an environment and get Console installation settings'), '\n',
            ('  ▼', 'blue'),
        ))
        account = Text.assemble(
            (tr('AutoMQ Console (control plane)'), 'bold'), '  ·  ', tr('EC2 or the same EKS cluster as Kafka'), '\n',
            ('  │  ', 'blue'), tr('Creates and manages Kafka clusters'), '\n',
            ('  ▼\n', 'blue'),
            (tr('Kafka cluster (data plane)'), 'bold'), '  ·  ', tr('EC2 or EKS'), '\n',
            ('  ├─ ', 'blue'), ('Data Bucket', 'bold'), '  ·  ', tr('S3 bucket for Kafka data and metadata'), '\n',
            ('  └─ ', 'blue'), ('Ops Bucket', 'bold'), '  ·  ', tr('S3 bucket for metrics and logs'),
        )
        self.console.print(Panel(
            account, title=Text(tr('Your AWS account'), style='bold'), title_align='left',
            box=box.ROUNDED if self.interactive else box.ASCII, border_style='blue',
            width=min(self.console.width, 64),
        ))
        self.console.print(Text.assemble(
            (tr('Kafka clients'), 'bold'), ('  ── ', 'blue'), tr('Read and write messages'),
            (' ──▶  ', 'blue'), (tr('Kafka cluster'), 'bold'),
        ))
        self.console.print()
        self.console.print(Text(tr(
            'If this is your first AutoMQ deployment, read {0} to learn what each component does and what you and AutoMQ manage.',
            'What is AutoMQ BYOC?',
        )))
        self(OVERVIEW_URL)
        self.console.print()

    def prose(self, value):
        text = str(value)
        self.console.print(Text(text, style=self._status_style(text)))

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
            self.console.print(Text(title, style='bold'))

    def result_heading(self, title):
        if not self.interactive:
            self.heading(title)
            return
        self.console.print()
        self.console.print(Rule(Text(title, style='bold blue'), align='left', style='blue'),
                           width=min(self.console.width, 72))

    def label(self, text):
        self.console.print(Text(text, style='bold'))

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
            rows.append(Padding(Text(section['summary']), (0, 1, 0, 2)))
            if not expandable and section['plainDetail']:
                rows.append(Padding(Text(section['plainDetail']), (0, 1, 0, 2)))
            elif expanded == index:
                rows.append(Padding(detail, (1, 1, 0, 2)))
        return Panel(
            Group(Text(' ! ' + notice['title'] + ' ', style='bold red reverse'), Text(), *rows),
            width=width, padding=0, box=box.ROUNDED if self.interactive else box.ASCII,
        )

    def step_overview(self, title, text, *, supplementary=False):
        self.console.print()
        self.console.print(Text(title, style='cyan'))
        self.console.print(Text(text, style=self.supplementary_style if supplementary else None))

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
        self.console.print(Text(text, style='bold'))

    def step_view(self, title, lines):
        self.console.print()
        self.console.print(Panel(
            Text('\n'.join(lines)), title=Text(title, style='bold blue'), title_align='left',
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
            table.add_row(Text(f'{key}.', style='bold blue'), Text(label))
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
    def operation(self, label, interval=10):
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
            self.progress.remove_task(task)
            self.depth -= 1
            if self.depth == 0:
                self.progress.stop()
                self.progress = None
            self(tr('{0}: {1} ({2:.1f}s)', tr(outcome), label, monotonic() - started))
