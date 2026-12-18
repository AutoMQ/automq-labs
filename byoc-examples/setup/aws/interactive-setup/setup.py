#!/usr/bin/env python3
"""Interactive AWS AutoMQ setup. Deploy Kafka with Console or directly to EKS with Helm."""
import argparse
import codecs
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import secrets
import string
import shlex
import sys
import time
import unicodedata
import uuid
import warnings

from error_presentation import ErrorPresentation
from i18n import LANGUAGES, setup_language_guidance, tr, use_language
from core import (AWS, AWSReadError, AWSWriteError, Back, HOME_IMAGE_PATTERN, ManualEntry, RetryNode, SetupError, export, name_of, parse_home, policies,
                  private_zone_name, private_zone_reference,
                  new_api_credentials, role_commands, aws_command, tags, track_generated_files,
                  validate_console_sg, validate_network, validate_role, validate_vpc, write_private, zone_commands,
                  zone_execution_policy)


from console import CONSOLE_EC2_INSTANCE_TYPE, generate_console
from home import HOME_ORIGIN, read_subscription
from endpoints import (
    egress_impact, inspect_endpoints, inspect_required_network, interface_endpoint_use, s3_command, unrestricted_s3_policy,
)
from network_preflight import write_network_preflight
from deployment_layout import bundle_root, section_directory
from manual_verification import VerificationCommand
from option_details import option_guide
from progress import ReportingAWS, operation
from readiness_wait import Observation, Policy, State, wait
import wizard_diagnostics as diagnostics
from wizard_diagnostics import record_wait_progress


PASTE_START = '\x1b[200~'
PASTE_END = '\x1b[201~'
HOME_PASTE_IMAGE_END = re.compile(rf'(?:^|[ \t])([\'"]?){HOME_IMAGE_PATTERN}\1[ \t]*$')
# SS3 (xterm), CSI (VT220) and the Linux console encode function keys differently.
F2_SEQUENCES = ('\x1bOQ', '\x1b[12~', '\x1b[[B')
F3_SEQUENCES = ('\x1bOR', '\x1b[13~', '\x1b[[C')
STEP_SHORTCUTS = {
    **dict.fromkeys(F2_SEQUENCES, 'summary'), **dict.fromkeys(F3_SEQUENCES, 'options'),
    '\x0c': 'docs', ':summary': 'summary', ':options': 'options', ':docs': 'docs',
}
ERROR_NAVIGATION = ('\x1b[Z', '\x1b[A', '\x1b[B', '\x1bOA', '\x1bOB', '\x1b[5~', '\x1b[6~')

class InteractiveTerminalRequired(SetupError):
    pass


class OfflineAWS:
    def __init__(self, region):
        self.region = region

    def read(self, *args, **kwargs):
        raise RuntimeError('AWS calls must be deferred during manual configuration')

    create_hosted_zone = tag_hosted_zone = read


def _terminal_events(stream, *, error_navigation=False):
    """Read complete function keys and bracketed-paste delimiters as single events."""
    # Do not prefetch keys from the shared terminal. A shortcut can hand input
    # to the Huh subprocess before Python reads the next key.
    decoder = codecs.getincrementaldecoder(stream.encoding or 'utf-8')(errors=stream.errors or 'replace')
    fd = stream.fileno()
    prefix = ''
    markers = (PASTE_START, PASTE_END, *F2_SEQUENCES, *F3_SEQUENCES)
    if error_navigation:
        markers += ERROR_NAVIGATION
    characters = (char for byte in iter(lambda: os.read(fd, 1), b'') for char in decoder.decode(byte))
    for char in characters:
        if char == '\x1b' and prefix:
            yield from prefix
            prefix = ''
        prefix += char
        if prefix in markers:
            yield prefix
            prefix = ''
        elif not any(marker.startswith(prefix) for marker in markers):
            yield from prefix
            prefix = ''
        elif error_navigation and prefix == '\x1b' and not select.select([fd], [], [], 0.05)[0]:
            yield prefix
            prefix = ''
    yield from prefix
    yield from decoder.decode(b'', final=True)


def _supports_bracketed_paste():
    return (os.name == 'posix' and sys.stdin.isatty() and sys.stdout.isatty()
            and os.environ.get('TERM') != 'dumb')


def _read_visible_line(prompt):
    if _supports_bracketed_paste():
        return _read_terminal_line(prompt, hidden=False)
    return input(prompt)


@contextmanager
def _terminal_input():
    import termios
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    mode = old[:]
    mode[6] = old[6][:]
    # macOS canonical input also truncates long pasted lines; buffer lines here.
    mode[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON)
    mode[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR)
    mode[6][termios.VMIN] = 1
    mode[6][termios.VTIME] = 0
    bracketed = _supports_bracketed_paste()
    try:
        termios.tcsetattr(fd, termios.TCSANOW, mode)
        if bracketed:
            print('\x1b[?2004h', end='', flush=True)
        yield
    finally:
        try:
            if bracketed:
                print('\x1b[?2004l', end='', flush=True)
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, old)
        print()


def _read_private_line(shortcut=None):
    if os.name != 'posix' or not sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            try:
                return getpass.getpass('> ')
            except getpass.GetPassWarning:
                raise InteractiveTerminalRequired(tr('Use an interactive terminal to enter a password or token securely.')) from None
    return _read_terminal_line('> ', hidden=True, shortcut=shortcut)


def _echoable(value):
    return ''.join(' ' if unicodedata.category(char) == 'Cc' else char for char in value)


def _read_terminal_line(prompt, *, hidden, shortcut=None, error_input=None):
    characters = []
    paste = None
    rejected = False
    with _terminal_input(), error_input or nullcontext():
        if not error_input:
            print(prompt, end='', flush=True)
        for event in _terminal_events(sys.stdin, error_navigation=error_input is not None):
            if event == PASTE_START:
                paste = []
            elif paste is not None:
                if event == PASTE_END:
                    value = ''.join(paste).replace('\r\n', '\n').replace('\r', '\n')
                    paste = None
                    if hidden:
                        rejected = any(unicodedata.category(char) == 'Cc' for char in value)
                        if rejected:
                            notice = tr('Paste a single-line value without control characters.')
                        else:
                            characters.extend(value)
                            notice = tr('Paste received. Press Enter to submit.')
                        print('\n' + notice, flush=True)
                        print(prompt, end='', flush=True)
                    else:
                        characters.extend(value)
                        if error_input:
                            error_input.set_draft(_echoable(''.join(characters)))
                        else:
                            print(_echoable(value), end='', flush=True)
                else:
                    paste.append(event)
            elif error_input and error_input.handle(event):
                continue
            elif event in ('\r', '\n'):
                if not rejected:
                    return ''.join(characters)
            elif event == '\x04':
                raise EOFError()
            elif shortcut and shortcut(event):
                if not error_input:
                    print(prompt + ('' if hidden else _echoable(''.join(characters))), end='', flush=True)
            elif event in ('\x7f', '\b', '\x15', '\x17'):
                end = len(characters)
                if event == '\x15':
                    start = 0
                elif event == '\x17':
                    start = end
                    while start > 0 and characters[start - 1].isspace():
                        start -= 1
                    while start > 0 and not characters[start - 1].isspace():
                        start -= 1
                else:
                    start = max(0, end - 1)
                if not hidden and not error_input:
                    from rich.cells import cell_len
                    print('\b \b' * cell_len(_echoable(characters[start:])), end='', flush=True)
                del characters[start:]
                if error_input and not hidden:
                    error_input.set_draft(_echoable(''.join(characters)))
                rejected = False
            elif len(event) == 1 and unicodedata.category(event) != 'Cc':
                characters.append(event)
                if error_input and not hidden:
                    error_input.set_draft(_echoable(''.join(characters)))
                elif not hidden:
                    print(event, end='', flush=True)
                rejected = False
        raise EOFError()


def _queued_terminal_text(stream):
    """Include text already queued after an unframed paste's image line."""
    fd = stream.fileno()
    blocking = os.get_blocking(fd)
    pending = bytearray()
    try:
        os.set_blocking(fd, False)
        for chunk in iter(lambda: os.read(fd, 4096), b''):
            pending.extend(chunk)
    except BlockingIOError:
        pass
    finally:
        os.set_blocking(fd, blocking)
    return pending.decode(stream.encoding or 'utf-8', errors=stream.errors or 'replace')


def read_home_command(shortcut=None, *, show_shortcuts=None, retry=False, error_input=None):
    """Submit the complete installation paste while keeping it hidden."""
    if os.name != 'posix' or not sys.stdin.isatty():
        raise InteractiveTerminalRequired(tr('Use an interactive terminal to paste the installation command securely.'))
    lines = []
    characters = []
    paste = None
    previous_cr = False
    def show_paste_message(message, *, prompt=False):
        if error_input:
            error_input.set_message(message)
        else:
            print('\n' + message, flush=True)
            if prompt:
                print('> ', end='', flush=True)

    with _terminal_input(), error_input or nullcontext():
        if not error_input:
            print('\n' + tr('Paste the full Docker command. Your input is hidden.'))
            if not retry:
                print(tr('The wizard checks the command as soon as it recognizes the end of the paste. If the last line has no line break, press Enter once. Enter b to go back.'))
                if show_shortcuts:
                    print()
                    show_shortcuts()
            print('\n> ', end='', flush=True)
        for char in _terminal_events(sys.stdin, error_navigation=error_input is not None):
            if paste is not None:
                if char == PASTE_END:
                    command = ''.join(paste).replace('\r\n', '\n').replace('\r', '\n').strip('\n')
                    if command.strip():
                        return command
                    paste = None
                    lines.clear()
                    characters.clear()
                    previous_cr = False
                    show_paste_message(tr('No command received. Paste the full Docker command.'), prompt=True)
                else:
                    paste.append(char)
                continue
            if char == '\x04':
                raise EOFError()
            if char == PASTE_START:
                paste = []
                continue
            if char == PASTE_END:
                continue
            # A Tab in a continuous plain paste remains indentation. A Tab
            # typed on its own can open details without discarding the draft.
            in_plain_paste = char == '\t' and (lines or characters) and select.select([sys.stdin], [], [], 0)[0]
            after_cr, previous_cr = previous_cr, char == '\r'
            if char == '\n' and after_cr:
                continue
            if error_input and not in_plain_paste and error_input.handle(char):
                continue
            if shortcut and not in_plain_paste and shortcut(char):
                if not error_input:
                    print('> ', end='', flush=True)
                previous_cr = False
                continue
            if char in ('\x7f', '\b'):
                if characters:
                    characters.pop()
                continue
            if char not in ('\n', '\r'):
                characters.append(char)
                continue
            line = ''.join(characters)
            characters = []
            if line.strip() == 'b' and not lines:
                raise Back()
            if not line.strip():
                if lines:
                    return '\n'.join(lines)
                show_paste_message(tr('No command received. Paste the full Docker command.'), prompt=True)
                continue
            lines.append(line)
            if HOME_PASTE_IMAGE_END.search(line):
                # Consume queued CRLF, trailing blank lines and any extra text
                # with echo still off. The parser can reject an appended command.
                suffix = _queued_terminal_text(sys.stdin).replace('\r\n', '\n').replace('\r', '\n')
                return '\n'.join(lines + ([suffix.strip('\n')] if suffix.strip('\n') else []))
            if len(lines) == 1 and not line.rstrip().endswith('\\'):
                show_paste_message(tr('The wizard is waiting for the final image line. If the paste is incomplete, press Enter on an empty line to check it.'))
        raise EOFError()


class UI:
    def __init__(self, read=_read_visible_line, show=print, forms=None):
        self.read = read
        self.forms = forms
        if show is print:
            from display import Display
            show = Display()
        self.show = show
        self.step_views = {}
        self.error_notice = None
        self.manual_available = False
        self.step_inputs = None
        self.used_prompt_defaults = set()
        self.preparation_target = None

    def remembered_input(self, kind, label, default=None):
        if self.step_inputs is None:
            return default
        return self.step_inputs.get((kind, label), default)

    def remember_input(self, kind, label, value):
        if self.step_inputs is not None:
            self.step_inputs[kind, label] = value

    def manual_action(self):
        return tr('m. Enter resource details manually') if self.manual_available else None

    def show_verification(self, check, *, script=None, number=None):
        if script is not None:
            self.show(shlex.join(['bash', str(script)]))
        self.explain(check.expected if number is None else f'{number}. {check.expected}')
        if script is None:
            self.show(check.command)

    def show_planned_file(self, path):
        self.explain(tr('The wizard will save this file at {0} when it generates the deployment files.', path.resolve()))

    def set_step_info(self, summary, references):
        self.step_views = {'summary': [
            tr('Current deployment summary'), tr('Review the deployment settings you have confirmed so far.'), '', *summary,
        ]}
        if references:
            self.step_views['docs'] = [
                tr('Official documentation for this step'),
                tr('Use these guides to check the requirements and configuration for this step.'), '', *references,
            ]
        if self.forms:
            self.forms.step_views = self.step_views

    def step_info_hint(self, terminal):
        if not self.step_views:
            return
        bindings = []
        if 'summary' in self.step_views:
            bindings.append(('F2' if terminal else ':summary', tr('View summary')))
        if 'options' in self.step_views:
            bindings.append(('F3' if terminal else ':options', tr('Option details')))
        if 'docs' in self.step_views:
            bindings.append(('Ctrl+L' if terminal else ':docs', tr('Official docs')))
        if hasattr(self.show, 'shortcut_hint'):
            self.show.shortcut_hint(tr('Keyboard shortcuts: {0}', ''), bindings)
        else:
            hint = ' · '.join(f'{key} {label}' for key, label in bindings)
            self.explain(tr('Keyboard shortcuts: {0}', hint))

    @contextmanager
    def option_view(self, title, options, actions=(), *, numbered=True):
        guide = option_guide(title, options, actions, numbered=numbered)
        if not guide:
            yield
            return
        previous = self.step_views.get('options')
        self.step_views['options'] = guide.text_lines()
        if self.forms:
            previous_guide = getattr(self.forms, 'option_guide', None)
            self.forms.option_guide = guide
            self.forms.step_views = self.step_views
        try:
            yield
        finally:
            if self.forms:
                self.forms.option_guide = previous_guide
            if previous is None:
                self.step_views.pop('options')
            else:
                self.step_views['options'] = previous

    def show_step_shortcut(self, key):
        view = self.step_views.get(STEP_SHORTCUTS.get(key))
        if not view:
            return False
        title, *lines = view
        if getattr(self.show, 'interactive', False):
            self.show.step_view(title, lines)
        else:
            self.section(title)
            for line in lines:
                if line.startswith('https://'):
                    self.show(line)
                else:
                    self.explain(line)
            self.show('')
        return True

    def heading(self, title, step=False):
        if hasattr(self.show, 'heading'):
            self.show.heading(title, step)
        else:
            self.show('')
            self.show(title)
            self.show('')

    def section(self, title):
        self.heading(title)

    def result_heading(self, title):
        getattr(self.show, 'result_heading', self.section)(title)

    def label(self, title):
        getattr(self.show, 'label', self.show)(title)

    def notice_heading(self, title, kind):
        if hasattr(self.show, 'notice_heading'):
            self.show.notice_heading(title, kind)
        else:
            markers = {'error': '!', 'reason': '•', 'recovery': '→', 'details': '›'}
            self.section(f'{markers[kind]} {title}')

    def show_error(self, title, error, *, recovery=(), expand=True, raw_input=False, field_input=False):
        diagnostics.record_error(error)
        fields = diagnostics.error_fields(error)
        code = (fields.get('verification_phase') or fields.get('diagnostic_code')
                or fields.get('aws_code') or fields.get('category'))
        presentation = ErrorPresentation.create(
            title, reason=error.message, impact=error.impact,
            recovery=(*error.recovery, *recovery), code=code)
        if hasattr(self.show, 'error_card'):
            from huh_ui import HuhForms
            notice = presentation.card()
            interactive = expand and self.show.interactive and (
                field_input or any(part['detail'] for part in notice['sections']))
            plain_field = (field_input and self.forms is None and self.read is _read_visible_line
                           and _supports_bracketed_paste())
            self.error_notice = notice if interactive and (raw_input or plain_field) else None
            inline_form = (interactive and not raw_input and self.forms is not None
                           and HuhForms.supports_error_card())
            if self.forms:
                self.forms.error_notice = notice if inline_form else None
            if self.error_notice is None and not inline_form:
                self.show.error_card(notice, expandable=False)
            return
        presentation.show_plain(self)

    def step_overview(self, text, *, supplementary=False):
        title = tr('Step overview')
        if hasattr(self.show, 'step_overview'):
            self.show.step_overview(title, text, supplementary=supplementary)
        else:
            self.section(title)
            self.explain(text)

    def explain(self, text):
        getattr(self.show, 'prose', self.show)(text)

    def menu(self, rows):
        if hasattr(self.show, 'menu'):
            self.show.menu(rows)
        else:
            for key, label in rows:
                self.show(f'{key}. {label}')

    def actions(self, *lines):
        if not lines:
            return
        if hasattr(self.show, 'actions'):
            self.show.actions(lines)
        else:
            for line in lines:
                self.show(line)

    def prompt(self, text, current=None, *, actions=(), current_label=None, initial='', remember=True):
        remember = remember and not actions and self.step_inputs is not None
        if remember and text not in self.used_prompt_defaults:
            current = self.remembered_input('text', text, current)
            self.used_prompt_defaults.add(text)
        if self.forms:
            default = '' if current is None else str(current)
            try:
                value = self.forms.input(text, placeholder=default, initial=initial).strip()
            finally:
                self.error_notice = None
            value = current if not value and current is not None else value
            if remember:
                self.remember_input('text', text, value)
            return value
        if self.error_notice and self.read is _read_visible_line and _supports_bracketed_paste():
            notice, self.error_notice = self.error_notice, None
            default_label = current if current_label is None else current_label
            title = text
            if default_label is not None:
                title += '\n' + tr('Current/default: {0} (Enter to keep)', default_label)
            error_input = self.show.error_input(notice, title)
            value = _read_terminal_line('> ', hidden=False, shortcut=self.show_step_shortcut,
                                        error_input=error_input).strip()
            if value.lower() == 'b':
                raise Back()
            value = current if not value and current is not None else value
            if remember:
                self.remember_input('text', text, value)
            return value
        self.show('')
        getattr(self.show, 'form_prompt', self.explain)(text)
        if current is not None:
            self.explain(tr('Current/default: {0} (Enter to keep)', current if current_label is None else current_label))
        if initial:
            self.explain(tr('Copy and correct the previous input.'))
            self.show(initial if initial.isprintable() else json.dumps(initial, ensure_ascii=False))
        terminal = self.read is _read_visible_line and _supports_bracketed_paste()
        self.show('')
        self.actions(*actions, tr('b. Back'))
        self.step_info_hint(terminal)
        self.show('')
        while True:
            if terminal and (self.step_views or self.error_notice):
                value = _read_terminal_line('> ', hidden=False, shortcut=self.show_step_shortcut).strip()
            else:
                value = self.read('> ').strip()
            if not self.show_step_shortcut(value):
                break
        if value.lower() == 'b':
            self.error_notice = None
            raise Back()
        self.error_notice = None
        value = current if not value and current is not None else value
        if remember:
            self.remember_input('text', text, value)
        return value

    def file(self, title, current=None):
        value = self.prompt(title, current)
        try:
            path = Path(value).expanduser()
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                # Drag-and-drop and copied shell paths may quote or escape spaces.
                parts = shlex.split(value)
                if len(parts) != 1 or parts[0] == value:
                    raise
                path = Path(parts[0]).expanduser()
                size = path.stat().st_size
            if size > 1024 * 1024:
                raise SetupError(tr('The file exceeds 1 MiB. Choose the requested text file with a size of 1 MiB or less.'))
            return path, path.read_text(encoding='utf-8')
        except FileNotFoundError:
            raise SetupError(tr('The file was not found on this machine. Enter its full path, or copy it here and enter the new path.')) from None
        except PermissionError:
            raise SetupError(tr('The wizard cannot read this file with your current permissions. Ask the file owner to grant read access or provide a readable copy.')) from None
        except IsADirectoryError:
            raise SetupError(tr('This path points to a directory. Enter the full path to the requested file.')) from None
        except UnicodeDecodeError:
            raise SetupError(tr('This file is not UTF-8 text. Select the requested text file or save a UTF-8 copy and enter its path.')) from None
        except (OSError, ValueError, RuntimeError):
            raise SetupError(tr('The wizard could not open this file. Enter a path to a readable local text file.')) from None

    def confirm(self, text, *, details=None, accept=None, decline=None, edit_label=None):
        if self.forms and details is None and accept is None and edit_label is None:
            try:
                if self.forms.confirm(text):
                    return
            except Back:
                pass
            raise RetryNode()
        controls = ['yes. ' + accept if accept else tr('yes. Confirm and continue')]
        shortcuts = (tr('d. View technical details'),) if details else ()
        if edit_label:
            controls.append('e. ' + edit_label)
        while True:
            self.section(tr('Confirmation'))
            self.explain(text)
            try:
                if self.forms:
                    value = self.form_action(tr('Next action'), (*controls, 'b. ' + decline if decline else tr('b. Back')),
                                             shortcuts=shortcuts)
                else:
                    prompt = (tr('Enter yes to confirm, e to edit, or b to go back.') if edit_label
                              else tr('Enter yes to confirm, or b to go back. Enter alone does not confirm.'))
                    value = self.prompt(prompt, actions=(*controls, *shortcuts))
            except Back:
                diagnostics.record_event('confirmation', outcome='declined')
                raise RetryNode() from None
            if value == 'yes':
                diagnostics.record_event('confirmation', outcome='accepted')
                return
            if value == 'e' and edit_label:
                diagnostics.record_event('confirmation', outcome='edit')
                return 'edit'
            if value == 'b':
                diagnostics.record_event('confirmation', outcome='declined')
                raise RetryNode()
            if value == 'd' and details:
                details()
                continue
            self.explain('! ' + tr('Explicit confirmation is required; Enter does not confirm.'))

    def confirm_dialog(self, title, message, *, accept, decline):
        if self.forms:
            try:
                accepted = self.forms.confirm(title, note=message, affirmative=accept, negative=decline)
            except Back:
                accepted = False
            diagnostics.record_event('confirmation', outcome='accepted' if accepted else 'declined')
            return accepted

        lines = (message, '', f'b. {decline}', f'yes. {accept}')
        if hasattr(self.show, 'step_view'):
            self.show.step_view(title, lines)
        else:
            self.section(title)
            for line in lines:
                self.show(line)
        while True:
            try:
                if self.prompt(tr('Enter yes to confirm or b to decline.'), remember=False).lower() == 'yes':
                    diagnostics.record_event('confirmation', outcome='accepted')
                    return True
            except Back:
                diagnostics.record_event('confirmation', outcome='declined')
                return False
            self.explain(tr('Explicit confirmation is required; Enter does not confirm.'))

    def secret(self, title):
        if self.forms:
            return self.forms.input(title, secret=True)
        self.show('')
        getattr(self.show, 'form_prompt', self.explain)(tr('{0} (hidden; b to go back)', title))
        if os.name == 'posix' and sys.stdin.isatty() and self.step_views:
            self.show('')
            self.step_info_hint(terminal=True)
            self.show('')
        try:
            value = _read_private_line(self.show_step_shortcut)
        finally:
            self.error_notice = None
        if value == 'b':
            raise Back()
        return value

    def form_action(self, title, lines, current='b', *, shortcuts=()):
        options = [tuple(line.split('. ', 1)) for line in lines]
        actions = (*lines, *shortcuts)
        with self.option_view(title, options, actions, numbered=False):
            return self.forms.select(title, options, current=current, actions=actions)

    def multi(self, title, labels, current, count, actions):
        options = [(str(index), label) for index, label in enumerate(labels, 1)]
        if self.forms:
            if not options:
                primary = [action for action in actions if action.partition('. ')[0] in ('c', 'm')]
                other_actions = [action for action in actions if action not in primary]
                choice = self.form_action(tr('Next action'), (*primary, *other_actions, tr('b. Back')))
                if choice == 'b':
                    raise Back()
                return choice
            selected = current.split(',') if current else []
            return self.forms.multi(title, options, selected, count, actions)
        self.section(title)
        if options:
            self.menu(options)
        prompt = tr('Enter numbers separated by commas (example: 1,2,3).') if options else tr('Next action')
        return self.prompt(prompt, current, actions=actions, remember=False)

    def preparation(self, path, back_label='Back to resource list', *, continue_label=None, show_script=False,
                    handoff=False, execution='aws'):
        if getattr(self, 'native_delivery', False) and execution == 'aws':
            raise SetupError(tr('Cloud changes are disabled during configuration. Review the deployment plan first.'))
        path = Path(path)
        target = self.preparation_target if execution == 'aws' else None
        can_run = target is not None or execution == 'local'
        self.section(tr('Preparation command'))
        refresh = continue_label or tr('r. Refresh after running the script')
        back = tr('b. {0}', tr(back_label))
        run_action = tr('l. Run the script from this machine')
        manual_action = tr('m. Show the command to run yourself')
        script_action = tr('d. View script contents')
        manual = not can_run
        if manual:
            self.show_preparation_handoff(path, handoff, show_script)
        while True:
            controls = (refresh,) if manual else (run_action, manual_action)
            shortcuts = (script_action,) if manual else (script_action, refresh)
            if self.forms:
                try:
                    choice = self.form_action(tr('Next action'), controls, current='r' if manual else 'l',
                                              shortcuts=(*shortcuts, back))
                except Back:
                    return 'b'
            else:
                self.actions(*controls, *shortcuts, back)
                with self.option_view(tr('Next action'), (), controls):
                    terminal = self.read is _read_visible_line and _supports_bracketed_paste()
                    self.step_info_hint(terminal)
                    if terminal:
                        choice = _read_terminal_line('> ', hidden=False, shortcut=self.show_step_shortcut).strip()
                    else:
                        choice = self.read('> ').strip()
                    if self.show_step_shortcut(choice):
                        continue
                    choice = choice.lower()
            if choice in ('r', 'b'):
                return choice
            if choice == 'd':
                self.show(path.read_text().rstrip())
            if choice == 'm' and not manual:
                manual = True
                self.show_preparation_handoff(path, handoff, show_script)
            if choice == 'l' and not manual:
                result = self.run_preparation_here(path, target)
                if result is True and execution == 'aws':
                    return 'r'
                if result is not None:
                    manual = True
                    if not result:
                        self.show_preparation_handoff(path, handoff, show_script)

    def show_preparation_handoff(self, path, handoff, show_script):
        self.explain(tr('Run the script from a terminal with the access described in this step. Then return to the wizard.'))
        if show_script:
            self.show(path.read_text().rstrip())
        self.show(tr('Command file: {0}', path))
        if handoff:
            self.explain(tr('Share the script and any files it references with the operator. Run this command from the folder containing the received files.'))
            self.show(shlex.join(['bash', path.name]))
        else:
            self.show(tr('Run file: bash {0}', shlex.quote(str(path))))

    def run_preparation_here(self, path, target):
        if getattr(self, 'native_delivery', False) and target is not None:
            raise SetupError(tr('Cloud changes are disabled during configuration. Review the deployment plan first.'))
        from deployment_preparation import PreparationError, aws_check_category, run, verify_preparation_account

        try:
            if path.is_symlink():
                raise OSError()
            script = path.read_text()
        except (OSError, UnicodeError):
            self.show_error(tr('Could not read the preparation script'), SetupError(
                tr('Return to the resource step and regenerate the command file before running it.')))
            return False
        if target:
            self.explain(tr('AWS account: {0} · Region: {1}', target['account'], target['region']))
        try:
            self.confirm(tr('Run this preparation script from this machine? {0}', path),
                         details=lambda: self.show(script.rstrip()),
                         accept=tr('Run the preparation script'))
        except RetryNode:
            return None
        try:
            if path.is_symlink() or path.read_text() != script:
                self.show_error(tr('The preparation script changed'), SetupError(
                    tr('Return to the resource step and review a freshly generated command before running it.')))
                return False
            if target:
                with operation(self.show, tr('Checking the AWS account for local execution'), stage='aws.preparation_account'):
                    verify_preparation_account(target)
            with operation(self.show, tr('Running the preparation script'), stage='deploy.operator_preparation_script'):
                stdout = run(['bash', str(path.resolve())], timeout=None)
        except (PreparationError, OSError, ValueError, KeyError, TypeError) as error:
            category = aws_check_category(error) if isinstance(error, PreparationError) else None
            reason = tr('The preparation script stopped before success was confirmed.')
            if category == 'aws_access':
                reason = tr('AWS denied an operation in the preparation script.')
            elif category == 'aws_credentials':
                reason = tr('The AWS CLI could not authenticate the current identity.')
            elif target and 'This preparation expects account' in str(error):
                reason = tr('The current AWS CLI identity is in a different account from this deployment.')
            details = ()
            if isinstance(error, PreparationError) and re.fullmatch(r'[A-Za-z0-9._-]+', error.code or ''):
                details = (tr('AWS error code · {0}', error.code),)
            recovery = (tr('Check the current AWS CLI identity and the permissions required by the script. Refresh the resource checks before retrying, or share the script with an administrator.')
                        if target else tr('Check the tools and file permissions needed by this script, then return to this step and try again.'))
            self.show_error(tr('Could not finish local preparation'), SetupError(reason, recovery=(recovery,), details=details))
            return False
        if target:
            self.explain(tr('The preparation command completed. The wizard will check the current resources again.'))
        elif stdout:
            self.show(stdout.rstrip())
        return True

    def retry_after_error(self, title, error):
        recovery = ()
        if isinstance(error, AWSReadError) or not error.recovery:
            recovery = (tr('After resolving the issue, choose Retry to run this check again.'),)
        self.show_error(title, error, recovery=recovery)
        controls = [tr('r. Retry')]
        if error.details:
            controls.append(tr('d. View diagnostics and verification commands'))
        if self.manual_available:
            controls.append(self.manual_action())
        while True:
            if self.forms:
                choice = self.form_action(tr('Next action'), (*controls, tr('b. Back')), current='r')
            else:
                with self.option_view(tr('Next action'), (), (*controls, tr('b. Back'))):
                    choice = self.prompt(tr('Enter r to retry or b to go back.'), actions=controls).lower()
            if choice == 'b':
                raise Back()
            if choice == 'm' and self.manual_available:
                diagnostics.record_event('navigation', action='manual_entry')
                raise ManualEntry()
            if choice == 'r':
                diagnostics.record_event('navigation', action='retry_check')
                return
            if choice == 'd' and error.details:
                self.notice_heading(tr('Check details'), 'details')
                for line in error.details:
                    self.show(line)
                self.show('')

    def choose(self, text, fetch, label, identity, current=None, prepare=None, refresh=True, *,
               empty_text=None, check_details=(), create=None, prepare_label=None, no_match=None, default_first=False,
               shortcuts=(), allow_manual_entry=True, refresh_label=None, primary=None, announce_selection=True,
               require_selection=False):
        """Put rows matched by primary above actions and inventory. An empty empty_text hides the empty state."""
        if getattr(self, 'native_delivery', False):
            create = prepare = None
        page = 0
        preferred = identity(current) if current is not None else None
        if refresh:
            preferred = self.remembered_input('resource', text, preferred)
        while True:
            try:
                rows = fetch()
            except SetupError as e:
                self.retry_after_error(tr('Could not load choices for {0}', text), e)
                continue
            current = next((row for row in rows if identity(row) == preferred),
                           rows[0] if default_first and rows and preferred is None else None)
            if preferred is not None and current is None:
                self.explain(tr("The previous selection is no longer available. Choose again."))
            first, inventory = [], []
            for index, row in enumerate(rows, 1):
                destination = first if primary and primary(row) else inventory
                destination.append((str(index), label(row)))
            while True:
                actions = list(shortcuts)
                manual = allow_manual_entry and self.manual_available
                primary_actions = []
                if create:
                    primary_actions.append(create[0])
                elif prepare:
                    primary_actions.append(prepare_label or tr('c. Create a new resource'))
                if manual:
                    primary_actions.append(self.manual_action())
                if refresh:
                    actions.append(refresh_label or tr('r. Refresh'))
                if check_details:
                    actions.append(tr('d. View why resources were excluded'))
                primary_options = [tuple(line.split('. ', 1)) for line in primary_actions]
                all_actions = (*primary_actions, *actions)
                with self.option_view(text, ((identity(row), label(row)) for row in rows), all_actions):
                    if self.forms and rows:
                        selected = next((str(index) for index, row in enumerate(rows, 1)
                                         if current is not None and identity(row) == identity(current)), '1')
                        options = [*first, *primary_options, *inventory]
                        if current is None and (require_selection or preferred is not None):
                            selected = None
                        choice = self.forms.select(text, options, current=selected, actions=all_actions, no_match=no_match)
                    elif self.forms:
                        if empty_text != '':
                            self.section(text)
                            if empty_text:
                                self.explain(empty_text)
                        title = tr('Next action') if empty_text is not None else tr('No resources found.')
                        choice = self.form_action(title, (*all_actions, tr('b. Back')),
                                                  current='r' if refresh and refresh_label else 'b')
                    else:
                        if rows or empty_text != '':
                            self.section(text)
                            if not rows:
                                self.explain(empty_text or tr('No resources found.'))
                        self.menu((*first, *primary_options, *inventory[page * 20:(page + 1) * 20]))
                        if (page + 1) * 20 < len(inventory):
                            actions.append(tr('n. Next page'))
                        if page > 0:
                            actions.append(tr('p. Previous page'))
                        if not rows and refresh_label:
                            hint = (tr('Enter the letter for the action you want.') if shortcuts
                                    else tr('Enter r to retry or b to go back.'))
                        else:
                            hint = (tr('Enter a resource number, exact ID/name or action letter.') if actions or primary_actions
                                    else tr('Enter an option number.'))
                        choice = self.prompt(hint, identity(current) if current is not None else None,
                                             actions=actions, current_label=label(current) if current is not None else None,
                                             remember=False)
                if choice == 'b' and self.forms:
                    raise Back()
                if choice == 'm' and manual:
                    diagnostics.record_event('navigation', action='manual_entry')
                    raise ManualEntry()
                if any(choice == line.partition('. ')[0] for line in shortcuts):
                    return choice, None
                if choice == 'r' and refresh:
                    diagnostics.record_event('navigation', action='refresh_choices')
                    page = 0
                    break
                if choice == 'n':
                    page = min(page + 1, max(0, (len(inventory) - 1) // 20))
                elif choice == 'p':
                    page = max(0, page - 1)
                elif choice == 'c' and create:
                    if create[1]():
                        page = 0
                        break
                elif choice == 'c' and prepare:
                    if self.preparation(prepare()) == 'r':
                        page = 0
                        break
                elif choice == 'd' and check_details:
                    self.section(tr('Check details'))
                    for line in check_details:
                        self.show(line)
                    try:
                        if self.forms:
                            self.form_action(tr('Next action'), (tr('b. Return to the selection list'),))
                        else:
                            self.prompt(tr('Press Enter to return to the selection list.'))
                    except Back:
                        pass
                else:
                    found = None if self.forms else next((row for row in rows if identity(row) == choice), None)
                    if found is None and str(choice).isdigit() and 1 <= int(choice) <= len(rows):
                        found = rows[int(choice) - 1]
                    if found is not None:
                        diagnostics.record_choice(rows, found, current)
                        if refresh:
                            self.remember_input('resource', text, identity(found))
                        if announce_selection:
                            self.explain(tr('\nSelected: {0}', label(found)))
                        return found
                    if require_selection and not choice:
                        self.explain(tr('No option selected. Enter a number from the list.'))
                    else:
                        self.explain(no_match or tr('No option matches that input. Enter a number shown in this list or the full resource ID or name.'))


def generate_initial_password():
    # Keep the password safe for both the environment file and the Helm Secret.
    groups = (string.ascii_uppercase, string.ascii_lowercase, string.digits, '-_.')
    alphabet = ''.join(groups)
    while True:
        value = ''.join(secrets.choice(alphabet) for _ in range(16))
        if all(any(c in group for c in value) for group in groups):
            return value


class Wizard:
    NODE_TITLES = {
        'console_choice': 'Choose AutoMQ Console', 'home': 'Get the Console installation command',
        'context': 'Choose VPC', 'cluster_name': 'Cluster name',
        'peak': 'Expected peak BytesIn', 'target': 'Cluster configuration',
        'network': 'Choose compute subnet', 'instance_type': 'Choose instance type',
        'dns': 'Private DNS', 'data_bucket': 'Data Bucket', 'cluster_sg': 'Cluster security group',
        'console_source': 'Console access source', 'console_sg': 'Console security group',
        'console_key': 'Console SSH key pair', 'console_password': 'Console initial admin password',
        'existing_console_subnet': 'Existing Console subnet',
        'service_access': 'VPC service access dependencies',
        'cluster_identity': 'AutoMQ Cluster Role', 'console_identity': 'Console Role',
        'review': 'Review and generate commands',
    }
    NODE_PURPOSES = {}
    NODE_BACKGROUND_OVERVIEWS = frozenset()
    NEW_CONSOLE_NODES = {'console_source', 'console_sg', 'console_key', 'console_password'}
    INDEPENDENT_INPUT_NODES = frozenset({
        'configuration_mode', 'console_choice', 'deployment', 'cluster_name', 'description',
        'layout', 'sizing', 'peak', 'read_peak', 'wal', 'fs_type',
        'transport', 'authentication', 'dns_mode', 'schema', 'metrics_mode', 'custom_tags',
    })
    TRANSIENT_INPUT_NODES = frozenset({
        'home', 'discovery_preflight', 'eks_prerequisites', 'console_eks', 'service_access', 'review',
    })

    def node_enabled(self, node):
        if node in self.NEW_CONSOLE_NODES:
            return self.state.get('console_mode') == 'new'
        if node == 'existing_console_subnet':
            return self.state.get('console_mode') == 'existing'
        return True

    def __init__(self, directory, ui=None, aws_factory=AWS, home_reader=read_subscription, *, resume=False, organized=False):
        self.directory = Path(directory).resolve()
        # A new output directory prevents stale downstream artifacts surviving Back or a rerun.
        if not resume and organized:
            from deployment_layout import create_bundle
            self.directory = create_bundle(self.directory)
        elif not resume:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.ui = ui or UI()
        self.aws_factory = lambda region: ReportingAWS(aws_factory(region), self.ui.show)
        self.home_reader = home_reader
        self.state = {}
        self.nodes = list(self.NODE_TITLES)
        self.snapshots = []
        self.fixed_nodes = set()
        self.artifact_owners = {}
        self.input_drafts = {}
        self.checkpoint = None
        self._vm_coverage = {}  # Advisory only. Do not persist a subnet inventory across sessions.

    def input_scope(self, node, upstream):
        if node in self.INDEPENDENT_INPUT_NODES:
            return (node,)
        home = upstream.get('home', {})
        return (node, home.get('environmentId'), home.get('region'), upstream.get('account'),
                upstream.get('deploy_type'), upstream.get('vpc', {}).get('VpcId'),
                upstream.get('eks', {}).get('arn'))

    def enable_configuration_modes(self):
        titles = {
            'configuration_mode': 'Choose how to provide AWS resources',
            'discovery_account': 'Target AWS account',
            'discovery_preflight': 'Check read access to AWS resources',
        }
        self.NODE_TITLES = {**self.NODE_TITLES, **titles}
        first = ['configuration_mode', 'console_choice', 'home', 'deployment', 'discovery_account',
                 'discovery_preflight']
        self.nodes = first + [node for node in self.nodes if node not in first]

    @property
    def manual_supported(self):
        return 'configuration_mode' in self.state

    def manual_enabled(self, group):
        return self.state.get('configuration_mode') == 'manual' or group in self.state.get('manual_groups', ())

    def configure_aws(self):
        region = self.state['home']['region']
        self.aws = OfflineAWS(region) if self.state.get('configuration_mode') == 'manual' else self.aws_factory(region)

    def configuration_mode(self):
        title = tr('How should the wizard get your AWS resources?')
        options = [
            ('automatic', tr('Discover AWS resources (recommended with read access)')),
            ('manual', tr('Enter resources manually')),
        ]
        self.ui.show('')
        self.ui.explain(tr('• Automatic discovery · Check your AWS CLI identity and read access. Choose resources from lists without copying IDs.'))
        self.ui.explain(tr('• Manual entry · Generate Terraform files without AWS access. Manual entry only checks input formats. Ask an administrator to verify the resources.'))
        self.ui.show('')
        self.ui.explain(tr('No AWS resources are changed.\nDeployment requires separate permissions and confirmation.'))
        current = next((option for option in options if option[0] == self.state.get('configuration_mode')), options[0])
        selected, _ = self.ui.choose(
            title, lambda: options, lambda row: row[1], lambda row: row[0], current, refresh=False,
            shortcuts=(tr('i. Review the read-only IAM policy before discovery'),))
        if selected == 'i':
            self.ui.explain(tr('Choose the platform and Region first. You can save the policy before starting AWS discovery.'))
        self.state['discovery_intent'] = 'review' if selected == 'i' else selected
        self.state['configuration_mode'] = 'automatic' if selected == 'i' else selected
        self.state.pop('manual_groups', None)
        self.state.pop('manual_vpc', None)

    def discovery_account(self):
        self.manual_discovery_account()

    def manual_discovery_account(self):
        from manual_resource_values import pattern

        region = self.state['home']['region']
        if self.state.get('console_mode') == 'software':
            self.ui.explain(tr('Enter the AWS account where Kafka will run. You selected Region {0}.', region))
        elif self.state.get('console_mode') == 'existing':
            self.ui.explain(tr('Enter the AWS account where Kafka will run. The existing Console environment uses '
                               'Region {0}.', region))
        else:
            self.ui.explain(tr('Enter the AWS account where Console and Kafka will run. The Region comes from the installation command: {0}.',
                               region))
        source = (tr('In the AWS console, open the account menu in the upper-right corner. Copy the 12-digit Account ID for the account that will host this deployment.'),
                  tr('With AWS CLI, the command prints the ID of the account you are signed in to.'))
        lookup = aws_command(self.state['home']['region'], 'sts', 'get-caller-identity',
                             '--query', 'Account', '--output', 'text')
        self.show_input_source(source, lookup)
        self.state['account'] = self.manual_input(tr('12-digit AWS account ID'), self.state.get('account'),
                                                   pattern(r'[0-9]{12}', '123456789012'), source=source, lookup=lookup)

    def switch_to_manual_configuration(self):
        if not self.state.get('account'):
            self.manual_discovery_account()
        self.state['configuration_mode'] = 'manual'
        self.state.pop('manual_groups', None)
        self.state['discovery_intent'] = 'manual'
        # Back must not restore automatic queries after an explicit switch to offline entry.
        for previous in self.snapshots:
            if previous.get('configuration_mode') == 'automatic':
                previous.update(configuration_mode='manual', discovery_intent='manual')
        self.configure_aws()

    def discovery_preflight(self):
        from discovery_permissions import discovery_policy, discovery_policy_groups, run_discovery_preflight

        if self.state['configuration_mode'] == 'manual':
            return
        region = self.state['home']['region']
        platform = self.state['deploy_type']
        console_mode = self.state['console_mode']
        policy_path = section_directory(self.directory, 'diagnostics') / 'discovery-read-policy.json'
        features = set(self.state.get('discovery_features', ()))
        self.state.pop('manual_vpc', None)
        if console_mode == 'software':
            self.ui.explain('• ' + tr('For Helm deployment on EKS, review the operator’s Kubernetes permissions and '
                               'the Kafka Pod IAM policy. The wizard exports both.'))
        elif console_mode == 'existing':
            self.ui.explain('• ' + tr('The existing Console needs permission to create and manage the new Kafka '
                               'cluster. Review the required Console and Kafka IAM policies before deploying.'))
        else:
            self.ui.explain('• ' + tr('AutoMQ Console (control plane) and Kafka (data plane) need their own runtime permissions. The wizard shows each component’s permissions during deployment review.'))

        def choose(title, options, *, policy=False):
            shortcuts = (tr('i. View and save the read-only IAM policy'),) if policy else ()
            return self.ui.choose(title, lambda: options, lambda row: row[1], lambda row: row[0],
                                  options[0], refresh=False, shortcuts=shortcuts)[0]

        manual_entry = ('manual', tr('Enter resources manually and export Terraform configuration (no AWS access required)'))

        def save_policy(account):
            policy = discovery_policy(region, platform, console_mode, account=account, features=features)
            write_private(policy_path, policy)
            return policy

        def show_policy():
            condition_text = {
                'aws:RequestedRegion': 'Requests must target AWS Region {0}.',
                'route53:VPCs': 'The VPC filter must match {0}.',
                's3:ResourceAccount': 'The S3 bucket must belong to AWS account {0}.',
            }
            if not self.state.get('account'):
                self.manual_discovery_account()
            account = self.state['account']
            policy = save_policy(account)
            self.ui.section(tr('AWS read-only policy for the wizard'))
            self.ui.explain(tr('AWS account: {0} · Region: {1}', account, region))
            self.ui.explain(tr('Share this JSON with your AWS administrator. Request the read permissions '
                               'needed for the checks you want the wizard to run.'))
            self.ui.show(str(policy_path))
            self.ui.explain(tr('An asterisk covers all matching resources. Where a permission has a condition, that condition also applies.'))
            for title, purpose, grants in discovery_policy_groups(policy, platform, console_mode, features=features):
                self.ui.section(tr(title))
                self.ui.explain(tr(purpose))
                for actions, resource, conditions in grants:
                    self.ui.show(', '.join(actions))
                    self.ui.explain(tr('Resource scope · {0}', resource))
                    for entries in conditions.values():
                        for key, value in entries.items():
                            self.ui.explain(tr(condition_text.get(key, '{0}'), value))
            while True:
                try:
                    choice = choose(tr('Read-only policy'), [
                        ('json', tr('Show the complete policy JSON')),
                        ('back', tr('Return to the permissions check')),
                    ])
                except Back:
                    break
                if choice == 'back':
                    break
                self.ui.section(tr('Complete read-only policy JSON'))
                self.ui.show(policy_path.read_text().rstrip())

        def recovery_choice(options, denied):
            while True:
                action = choose(tr('How do you want to resolve the AWS check?'), options, policy=denied)
                if action != 'i':
                    return action
                try:
                    show_policy()
                except Back:
                    continue

        # Older checkpoints did not disclose the preflight in the first choice.
        intent = self.state.get('discovery_intent')
        if intent == 'review' or (self.checkpoint and intent != 'automatic'):
            if intent == 'review':
                show_policy()
            else:
                self.ui.explain(tr('• Automatic discovery · Check your AWS CLI identity and read access. Choose resources from lists without copying IDs.'))
                self.ui.explain(tr('No AWS resources are changed.\nDeployment requires separate permissions and confirmation.'))
            while True:
                action = choose(tr('How should the wizard get your AWS resources?'),
                                [('automatic', tr('Start read-only discovery')), manual_entry], policy=True)
                if action != 'i':
                    break
                show_policy()
            if action == 'manual':
                self.switch_to_manual_configuration()
                return
            if intent == 'review' and console_mode != 'software':
                self.check_subscription(after_review=True)
            self.state['discovery_intent'] = 'automatic'

        while True:
            with operation(self.ui.show, tr('Checking the wizard’s read-only AWS access'), stage='aws.permissions_preflight'):
                result = run_discovery_preflight(self.aws, self.state.get('account'), platform, console_mode,
                                                 features=features)
            identity_error = result['identity_error']
            diagnostics.record_event(
                'permissions_checked', identity_verified=not bool(identity_error),
                failed=sum(row['status'] == 'failed' for row in result['checks']),
            )
            if identity_error:
                recovery = result.get('identity_recovery', ())
                if result.get('identity_category') == 'account_mismatch':
                    recovery = (tr('Sign in to the deployment account and check again. To change the AWS CLI profile, restart with the same output directory.'),)
                self.ui.show_error(tr('Could not verify the AWS identity for discovery'),
                                   SetupError(identity_error, recovery=recovery))
                options = [('retry', tr('Check the current AWS CLI identity again')), manual_entry]
                if recovery_choice(options, result.get('identity_category') == 'denied') == 'manual':
                    self.switch_to_manual_configuration()
                    return
                continue
            identity = result['identity']
            self.state['account'] = identity['Account']
            self.ui.explain(tr('AWS account: {0} · Region: {1}', identity['Account'], region))
            self.ui.explain(tr('Caller ARN: {0}', identity['Arn']))
            save_policy(identity['Account'])
            failed = [check for check in result['checks'] if check['status'] == 'failed']
            if not failed:
                break

            self.ui.section(tr('Read-only checks that need attention'))
            for check in failed:
                self.ui.show(check['action'])
                if check.get('reason'):
                    self.ui.explain(check['reason'])
                if check.get('command'):
                    self.ui.show(check['command'])
            for hint in dict.fromkeys(h for row in failed for h in row.get('recovery', ())):
                self.ui.explain(hint)
            denied = [row for row in failed if row.get('category') == 'denied']
            options = [('retry', tr('Check the current AWS CLI identity and access again')), manual_entry]
            if len(denied) == len(failed):
                if any(row['action'] == 'eks:ListClusters' for row in denied):
                    self.ui.explain(tr('To discover clusters, you need eks:ListClusters. Retry with read access or use manual entry.'))
                elif any(row['action'] == 'ec2:DescribeVpcs' for row in denied) and self.state.get('deploy_type') == 'K8S':
                    options.insert(0, ('vpc', tr('Choose EKS and enter its VPC CIDR manually')))
                elif any(row['action'] == 'ec2:DescribeVpcs' for row in denied):
                    options.insert(0, ('vpc', tr('Enter the VPC manually and continue discovery (recommended)')))
                else:
                    options.insert(0, ('current', tr('Continue discovery and enter values manually where available')))
            action = recovery_choice(options, bool(denied))
            if action == 'manual':
                self.switch_to_manual_configuration()
                return
            if action == 'vpc':
                self.state['manual_vpc'] = True
                break
            if action == 'current':
                break
        self._fixed_step = True
        self.state.pop('manual_groups', None)
        if failed:
            self.ui.explain(tr('Discovery stays on. Where manual entry is available, you can supply missing values at that step.'))
        else:
            self.ui.explain(tr('Read-only checks passed. Checks that need a selected resource or Kubernetes access run at the relevant step.'))

    def resource(self, group, discover, manual, *, read_errors=(AWSReadError,), failure=None):
        if self.manual_enabled(group):
            return manual()
        if not self.manual_supported:
            return discover()
        previous = self.ui.manual_available
        self.ui.manual_available = True
        try:
            while True:
                try:
                    return discover()
                except read_errors as error:
                    self.ui.retry_after_error(failure or tr('Could not discover AWS resources for this step'), error)
        except ManualEntry:
            self.ui.manual_available = previous
            groups = self.state.setdefault('manual_groups', [])
            groups.append(group)
            try:
                return manual()
            except (Back, RetryNode, SetupError):
                groups.remove(group)
                raise
        finally:
            self.ui.manual_available = previous

    def show_input_source(self, source, lookup):
        if source or lookup:
            self.ui.section(tr('Where to find these values'))
        for line in source:
            self.ui.explain(line)
        if lookup:
            self.ui.explain(tr('To look up the value by command, paste this line into another terminal with read access to the resource.'))
            self.ui.show(lookup)

    def manual_input(self, title, default, parse, *, entered=None, source=(), lookup=None):
        while True:
            raw = self.ui.prompt(title, default, remember=entered is None)
            try:
                value = str(raw).strip()
                if any(unicodedata.category(char).startswith('C') for char in value):
                    raise SetupError(tr('Remove control characters and enter the value again.'))
                parsed = parse(value)
                if entered is not None:
                    entered.append(value)
                return parsed
            except (ValueError, SetupError) as error:
                rejected = error if isinstance(error, SetupError) else SetupError(
                    tr('The value does not have the required format.'))
                recovery = source or (() if rejected.recovery else (tr('Correct the value and enter it again.'),))
                if lookup:
                    recovery = (*recovery, lookup)
                self.ui.show_error(tr('Could not accept {0}', title), rejected, recovery=recovery, field_input=True)

    def manual_fields(self, label, fields, checks, commands, *, owner_account=None, source=(), lookup=None,
                      choices=None):
        fields = list(fields)
        records = self.state.setdefault('manual_confirmations', {})
        previous = self.ui.remembered_input('manual', label, records.get(label, {}).get('entered', {}))
        self.show_input_source(source, lookup)
        while True:
            submitted = []
            values = {}
            for key, title, default, parse in fields:
                current = previous.get(key, default)
                options = choices.get(key) if choices else None
                if options:
                    selected = next((row for row in options if row[0] == current), options[0])
                    no_match = tr('No matching instance type. Choose from the available types ({0}).',
                                  ', '.join(row[0] for row in options))
                    value, _ = self.ui.choose(title, lambda: options, lambda row: row[1], lambda row: row[0],
                                              current=selected, refresh=False, no_match=no_match)
                    values[key] = parse(value)
                    submitted.append(value)
                else:
                    values[key] = self.manual_input(title, current, parse, entered=submitted,
                                                    source=source, lookup=lookup)
            previous = dict(zip((field[0] for field in fields), submitted))
            try:
                requirements = list(checks(values) if callable(checks) else checks)
                verification = list(commands(values) if callable(commands) else commands)
            except (ValueError, SetupError) as error:
                rejected = error if isinstance(error, SetupError) else SetupError(
                    tr('The values do not meet the requirements for this resource.'))
                self.ui.show_error(tr('Could not accept {0}', label), rejected,
                                   recovery=source or (tr('Review the values and correct them before continuing.'),),
                                   field_input=True)
                continue
            self.ui.section(tr('Verify {0} manually', label))
            account = owner_account(values) if callable(owner_account) else owner_account
            self.ui.explain(tr('Target AWS account {0} · Region {1}',
                               account or self.state['account'], self.state['home']['region']))
            for key, title, *_ in fields:
                if isinstance(values[key], (str, int)):
                    self.ui.explain(f'{title} · {values[key]}')
            if requirements:
                self.ui.section(tr('What to verify'))
            for line in requirements:
                self.ui.explain(line)
            if verification:
                self.ui.section(tr('Read-only commands and expected results'))
                scripts = [check.generated_script(self.directory) for check in verification]
                if any(scripts):
                    self.ui.explain(tr('The wizard saved the script at the path shown below. Open another terminal and paste the entire command.'))
                if not all(scripts):
                    self.ui.explain(tr('Copy the commands into another terminal and run them with read access to the resource. You can also check the settings in the relevant console.'))
                for index, (check, path) in enumerate(zip(verification, scripts), 1):
                    self.ui.show('')
                    self.ui.show_verification(check, script=path, number=index)
            self.ui.show('')
            if fields:
                self.ui.explain(tr('If a check fails, choose Edit values to use another resource, or ask the resource owner to fix the setting and check again.'))
            else:
                self.ui.explain(tr('If a check fails, ask the resource owner to fix the setting and check again before confirming.'))
            pending = False
            if self.state.get('console_mode') == 'software':
                options = [
                    ('later', tr('Keep these values and have the checks run before deployment')),
                    ('verified', tr('I ran the checks and verified these values')),
                    ('edit', tr('Edit values') if fields else tr('Go back')),
                ]
                choice, _ = self.ui.choose(tr('How should these resource checks be recorded?'), lambda: options,
                                           lambda row: row[1], lambda row: row[0], options[0], refresh=False)
                if choice == 'edit':
                    if not fields:
                        raise Back()
                    continue
                pending = choice == 'later'
            else:
                try:
                    self.ui.confirm(tr('Confirm only after the selected resources pass these checks.'),
                                    accept=tr('I verified the values and confirm they meet the requirements'),
                                    decline=tr('Edit values') if fields else tr('Go back'))
                except RetryNode:
                    if not fields:
                        raise Back() from None
                    continue
            records[label] = {'label': label, 'entered': previous, 'requirements': requirements,
                              'commands': verification, 'owner_account': account}
            if pending:
                records[label]['pending'] = True
            from manual_verification import manual_verification_paths

            checklist, script = manual_verification_paths(self.directory, self.state)
            self.ui.explain(tr('When you generate the deployment files, the wizard will save these checks and their expected results in {0}.',
                               checklist.resolve()))
            if verification and (not account or account == self.state['account']):
                self.ui.explain(tr('The read-only verification commands will also be available in {0}.', script.resolve()))
            self.ui.remember_input('manual', label, previous)
            return values

    def configuration_exported(self):
        if self.checkpoint:
            self.checkpoint.path.unlink(missing_ok=True)
            self.checkpoint = None

    def run(self, *, persist=False, resume=False, supplied_configs=None):
        if not persist:
            return self._run_steps(deepcopy(self.state), 0)
        from configuration_checkpoint import ConfigurationCheckpoint, locked
        from final_deployment import resume_command
        with locked(self.directory):
            self.checkpoint = ConfigurationCheckpoint(self.directory)
            initial, index = self.checkpoint.restore(self) if resume else (deepcopy(self.state), 0)
            # Older unfinished deployments predate this private-state ignore rule.
            if bundle_root(self.directory) != self.directory:
                try:
                    with (self.directory.parent / '.gitignore').open('x') as ignore:
                        ignore.write('*\n')
                except FileExistsError:
                    pass
            if resume and supplied_configs is not None and supplied_configs != initial.get('instance_configs', {}):
                raise SetupError(tr('The supplied instance settings differ from the saved configuration. Resume without --instance-configs to keep the confirmed values, or start a new output folder to use the changed file.'))
            if (resume and self.state.get('configuration_mode') == 'automatic' and 'discovery_preflight' in self.nodes
                    and index > self.nodes.index('discovery_preflight')):
                try:
                    caller = self.aws.read('sts', 'get-caller-identity')
                except SetupError as error:
                    hint = tr('Run the same resume command after correcting the problem. Your confirmed steps are saved.')
                    raise SetupError(error.message, recovery=(*error.recovery, hint)) from None
                if not isinstance(caller, dict) or caller.get('Account') != self.state.get('account'):
                    raise SetupError(tr('This configuration targets AWS account {0}. Switch the AWS CLI to that account and run the same resume command. Your confirmed steps are saved.', self.state.get('account')))
            if resume:
                self.ui.explain(tr('Resuming configuration in {0}.', self.directory))
                self.ui.explain(tr('Keep the original language option when resuming. '
                                   'Changing --lang may leave recorded check descriptions in the earlier language.'))
            try:
                return self._run_steps(initial, index)
            except (EOFError, KeyboardInterrupt):
                if self.checkpoint:
                    self.ui.explain(tr('To continue from this output folder, run:'))
                    self.ui.show(resume_command(self.directory))
                raise

    def _run_steps(self, initial_state, index):
        from step_info import reference_lines, summary_lines

        # Returning to an automatic step would run it again and bounce forward.
        self.fixed_nodes.update({'console_password', 'discovery_preflight'}.intersection(self.nodes[:index]))
        # Editing the resource list at review must not renumber already visited screens.
        displayed = {n for n in self.nodes[:index] if self.enabled_step(n) and self.show_step(n)}
        while index < len(self.nodes):
            self._fixed_step = False
            self.fixed_nodes.intersection_update(self.nodes[:index])
            if self.checkpoint:
                self.checkpoint.save(self, initial_state, index)
            try:
                node = self.nodes[index]
                if not self.enabled_step(node):
                    self.snapshots[index:] = [deepcopy(self.state)]
                    index += 1
                    continue
                displayed.intersection_update(self.nodes[:index])
                if self.show_step(node):
                    displayed.add(node)
                visible_nodes = [n for n in self.nodes[:index + 1] if n in displayed]
                title, purpose = self.step_text(node)
                confirmed = self.snapshots[index - 1] if index else initial_state
                input_scope = self.input_scope(node, confirmed)
                self.ui.step_inputs = (None if node in self.TRANSIENT_INPUT_NODES
                                       else self.input_drafts.get(input_scope, {}).copy())
                self.ui.used_prompt_defaults.clear()
                account = self.state.get('account')
                region = self.state.get('home', {}).get('region')
                self.ui.preparation_target = {'account': account, 'region': region} if account and region else None
                summary = summary_lines(confirmed, include_schedule=visible_nodes[-2:-1] == ['eks_schedule'])
                self.ui.set_step_info(summary, reference_lines(node, self.state))
                diagnostics.begin_step(node, len(visible_nodes), self.state)
                if node in displayed:
                    self.ui.heading(tr('Step {0} | {1}', len(visible_nodes), tr(title)), step=True)
                    if purpose:
                        self.ui.step_overview(tr(purpose), supplementary=node in self.NODE_BACKGROUND_OVERVIEWS)
                else:
                    self._fixed_step = True
                with track_generated_files() as paths:
                    try:
                        getattr(self, node)()
                    except SetupError as error:
                        if not error.details:
                            raise
                        self.ui.retry_after_error(tr('Could not finish {0}', tr(title)), error)
                        continue
                    finally:
                        for path in paths:
                            if path.is_relative_to(bundle_root(self.directory)):
                                self.artifact_owners[path] = index
                self.snapshots = self.snapshots[:index]
                self.snapshots.append(deepcopy(self.state))
                if self.ui.step_inputs is not None:
                    self.input_drafts[input_scope] = self.ui.step_inputs
                if self._fixed_step:
                    self.fixed_nodes.add(node)
                diagnostics.complete_step(self.state)
                index += 1
            except Back as back:
                if index == 0 and self.checkpoint:
                    from final_deployment import resume_command
                    self.ui.explain(tr('Configuration paused. To return to this step, run:'))
                    self.ui.show(resume_command(self.directory))
                    diagnostics.pause()
                    return self.state
                if back.target is not None:
                    index = self.nodes.index(back.target, 0, index)
                else:
                    index = max(0, index - 1)
                    while index > 0 and (self.nodes[index] in self.fixed_nodes or not self.enabled_step(self.nodes[index])):
                        index -= 1
                diagnostics.record_event('navigation', action='back', target_step=self.nodes[index])
                # Preserve a completed login from an older checkpoint before
                # discarding downstream snapshots. Never prefill a visible input.
                if 'console_password' in self.state or 'console_config' in self.state:
                    self._console_login_draft()
                # Keep the target node's prior selection, discard every later result.
                self.state = deepcopy(self.snapshots[index] if index < len(self.snapshots) else initial_state)
                self.snapshots = self.snapshots[:index + 1]
                for path, owner in list(self.artifact_owners.items()):
                    if owner > index:
                        path.unlink(missing_ok=True)
                        del self.artifact_owners[path]
                if 'home' in self.state:
                    self.configure_aws()
                else:
                    self.aws = None
                self.ui.show(tr('Previous inputs are available as defaults when you return to a step. Confirmations for later steps are cleared.'))
            except RetryNode:
                diagnostics.record_event('navigation', action='retry_step')
                self.ui.show(tr('Returned to the current node; confirmation was not retained.'))
            except (EOFError, KeyboardInterrupt):
                if self.checkpoint:
                    self.checkpoint.save(self, initial_state, index)
                    paused = self.step_text(self.nodes[index])[0]
                    self.ui.explain(tr('Configuration paused at “{0}”. The unfinished step will open again.', tr(paused)))
                raise
            except InteractiveTerminalRequired:
                raise
            except SetupError as e:
                recovery = () if e.recovery else (tr('Resolve the issue and try this step again. Use Back to change an earlier choice.'),)
                self.ui.show_error(tr('Could not finish {0}', tr(title)), e, recovery=recovery)
        self.ui.step_inputs = None
        self.configuration_exported()
        return self.state

    def step_text(self, node):
        return self.NODE_TITLES.get(node, node), self.NODE_PURPOSES.get(node)

    def show_step(self, node):
        return True

    def enabled_step(self, node):
        if node == 'discovery_account' and self.state.get('configuration_mode') == 'automatic':
            return False
        if node == 'discovery_preflight' and self.state.get('configuration_mode') == 'manual':
            return False
        return self.node_enabled(node)

    def console_choice(self):
        self.ui.show(tr('Configure the Console environment before preparing cluster resources.'))
        self.ui.section(tr('Choose AutoMQ Console'))
        self.ui.show(tr('1. Install new EC2 Console (default)'))
        self.ui.show(tr('2. Use existing Console'))
        mode = self.ui.prompt(tr('Select'), '2' if self.state.get('console_mode') == 'existing' else '1')
        if mode not in ['1', '2']:
            raise SetupError(tr('Enter 1 to install a new Console, or 2 to use an existing Console.'))
        self.state['console_mode'] = 'new' if mode == '1' else 'existing'

    def home(self):
        if 'home' in self.state:
            self.ui.show(tr('The installation command is saved for this run.'))
            options = [('keep', tr('Keep current installation command')), ('replace', tr('Replace installation command'))]
            if self.ui.choose(tr('Console installation command'), lambda: options, lambda row: row[1], lambda row: row[0],
                              current=options[0], refresh=False)[0] == 'keep':
                self.check_subscription()
                return
        self.ui.explain(tr('Sign in to AutoMQ Cloud to get the installation command for your environment.'))
        self.ui.show(HOME_ORIGIN)
        if self.state.get('console_mode') == 'existing':
            self.ui.explain('• ' + tr('Open the environment for your existing Console. In Environment Details, copy the full Docker command under Installation Script.'))
            self.ui.explain(tr('Use the command from the environment where you want to add Kafka. You do not '
                               'need to reinstall Console.'))
        else:
            self.ui.explain('• ' + tr('For a new environment, select Create Environment. Choose AWS and your target region, then copy the full Docker command from the setup page.'))
            self.ui.explain('• ' + tr('If you already registered the environment, copy the command under Installation Script in Environment Details.'))
        self.ui.show('')
        self.ui.explain(tr(
            'Check the Region and the S3 bucket for metrics and logs (Ops Bucket) in the settings read from this command.'
        ))
        retry = False
        while True:
            error_input = None
            if self.ui.error_notice:
                error_input = self.ui.show.error_input(
                    self.ui.error_notice, tr('Paste the full Docker command. Your input is hidden.'))
            try:
                command = read_home_command(
                    self.ui.show_step_shortcut, show_shortcuts=lambda: self.ui.step_info_hint(terminal=True),
                    retry=retry, error_input=error_input,
                )
            finally:
                self.ui.error_notice = None
                if self.ui.forms:
                    self.ui.forms.error_notice = None
            try:
                self.state['home'] = parse_home(command)
                break
            except SetupError as e:
                self.ui.show_error(tr('The installation command could not be accepted'), e, raw_input=True, recovery=(
                    tr('Open the intended AWS environment in AutoMQ Cloud. In Environment Details → Installation Script, copy the full command from docker run or sudo docker run through the final image line.'),
                    tr('Paste it at the hidden prompt. The wizard checks it automatically when it recognizes the end. If the last line has no line break, press Enter once. Enter b to go back.'),
                ))
                retry = True
        self.configure_aws()
        self.check_subscription()

    def check_subscription(self, *, after_review=False):
        # A policy preview may still end in fully offline manual entry.
        if self.state.get('discovery_intent') == 'review' and not after_review:
            return
        if self.state.get('configuration_mode') == 'manual':
            self.ui.explain(tr('Check that the environment has an active subscription or trial before deploying.'))
            return
        with operation(self.ui.show, tr('Checking the subscription or trial for this environment'), stage='console.subscription'):
            self.state['subscription'] = self.home_reader(self.state['home'])
        self.ui.show(tr('AutoMQ Cloud confirmed an available subscription or trial for this environment.'))

    def context(self):
        self._vm_coverage.clear()
        if self.state.get('manual_vpc'):
            self._manual_context()
        else:
            self.resource('network', self._discover_context, self._manual_context)
        if self.state['console_mode'] == 'existing':
            self.ui.confirm(tr('Confirm the existing Console manages this VPC. You will provide its address and service-account credentials before submitting the cluster request.'))

    def _manual_context(self, *, cluster_vpc=None):
        from manual_resource_values import ipv4_cidr, pattern

        region = self.state['home']['region']
        current = self.state.get('vpc', {})

        def commands(values):
            vpc = cluster_vpc or values['VpcId']
            return [
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-vpcs', '--vpc-ids', vpc, '--output', 'json',
                                '--query', 'Vpcs[0].{VpcId:VpcId,CidrBlock:CidrBlock,State:State}'),
                    tr('Verify VpcId is {0}, CidrBlock is {1}, and State is available.', vpc, values['CidrBlock'])),
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-vpc-attribute', '--vpc-id', vpc,
                                '--attribute', 'enableDnsSupport', '--query', 'EnableDnsSupport.Value', '--output', 'json'),
                    tr('DNS resolution is enabled when EnableDnsSupport.Value returns true.')),
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-vpc-attribute', '--vpc-id', vpc,
                                '--attribute', 'enableDnsHostnames', '--query', 'EnableDnsHostnames.Value', '--output', 'json'),
                    tr('DNS hostnames are enabled when EnableDnsHostnames.Value returns true.')),
            ]

        requirements = [
            tr('Open Amazon VPC → Your VPCs → select the VPC → Details. Verify its ID, primary IPv4 CIDR and state. DNS resolution and DNS hostnames must both be enabled.'),
            tr('If either DNS check returns false, have the VPC owner enable that setting in Actions → Edit VPC settings and check again. If a command cannot find the VPC or read its settings, check the AWS account, Region and read permissions.'),
        ]
        if self.state.get('deploy_type') == 'K8S':
            requirements.append(tr('For EKS, verify that the selected Kubernetes cluster uses this VPC.'))
        fields = []
        if cluster_vpc:
            self.ui.explain(tr('EKS uses VPC {0}. Enter its primary IPv4 CIDR and verify its DNS settings.', cluster_vpc))
        else:
            fields.append(('VpcId', tr('VPC ID'), current.get('VpcId'),
                           pattern(r'vpc-(?:[0-9a-f]{8}|[0-9a-f]{17})', 'vpc-0123456789abcdef0')))
        fields.append(('CidrBlock', tr('VPC IPv4 CIDR'), current.get('CidrBlock'), ipv4_cidr))
        self.state['vpc'] = self.manual_fields('VPC', fields, requirements, commands, source=(
            tr('In Amazon VPC → Your VPCs, select the Region and VPC for this deployment. In Details, copy VPC ID and the primary IPv4 CIDR from the same VPC.'),
            tr('If you use the command, take VpcId and CidrBlock from the same record. Name and VPC ID can help you distinguish VPCs with the same CIDR.'),
        ), lookup=aws_command(region, 'ec2', 'describe-vpcs', '--output', 'json',
                              '--query', 'Vpcs[].{VpcId:VpcId,CidrBlock:CidrBlock,Tags:Tags[?Key==`Name`].Value}'))

        if cluster_vpc:
            self.state['vpc']['VpcId'] = cluster_vpc

    def _check_discovery_identity(self):
        self.configure_aws()
        region = self.aws.region
        eks = self.state.get('deploy_type') == 'K8S'
        failure = (tr('Could not verify the AWS identity for EKS selection') if eks
                   else tr('Could not verify the AWS identity for VPC selection'))
        while True:
            try:
                caller = self.aws.read('sts', 'get-caller-identity')
                account = caller.get('Account') if isinstance(caller, dict) else None
                if not isinstance(account, str) or not re.fullmatch(r'[0-9]{12}', account):
                    command = aws_command(region, 'sts', 'get-caller-identity', '--output', 'json')
                    raise AWSReadError('sts', 'get-caller-identity', 'UnexpectedResponse', command)
                if self.manual_supported and account != self.state['account']:
                    raise SetupError(tr('AWS CLI is using account {0}. This deployment targets account {1}.',
                                        account, self.state['account']),
                                     recovery=(tr('Switch to the correct AWS CLI profile or go back to manual entry.') if eks
                                               else tr('Switch to the correct AWS CLI profile or enter the VPC manually.'),))
                break
            except AWSReadError as error:
                self.ui.retry_after_error(failure, error if eks else self.vpc_read_failure(error))
            except SetupError as error:
                self.ui.retry_after_error(failure, error)
        self.state['account'] = account
        self.ui.explain(tr('AWS account: {0} · Region: {1}', account, region))
        return caller

    def _discover_context(self):
        caller = self._check_discovery_identity()
        region = self.aws.region
        account = self.state['account']

        vm = self.state.get('configuration_mode') == 'automatic' and self.state.get('deploy_type') == 'IAAS'
        coverage, excluded = {}, []

        def vpcs():
            from resources import vm_subnet_coverage

            coverage.clear()
            excluded.clear()
            while True:
                try:
                    result = self.aws.read('ec2', 'describe-vpcs')
                    rows = result.get('Vpcs') if isinstance(result, dict) else None
                    if not isinstance(rows, list) or any(
                        not isinstance(row, dict) or any(not isinstance(row.get(field), str) or not row[field]
                                                         for field in ('VpcId', 'CidrBlock'))
                        for row in rows
                    ):
                        command = aws_command(region, 'ec2', 'describe-vpcs', '--output', 'json')
                        raise AWSReadError('ec2', 'describe-vpcs', 'UnexpectedResponse', command)
                    break
                except AWSReadError as error:
                    self.ui.retry_after_error(tr('Could not read the VPC list in {0}', region),
                                              self.vpc_read_failure(error, caller=caller, listing=True))
            self.state['vpc_names'] = {row['VpcId']: name_of(row) for row in rows}
            if not rows:
                self.ui.explain(empty)
                return []
            if not vm:
                self.ui.explain(tr('Found {0} VPCs. Each row is one VPC.', len(rows)))
                return rows
            try:
                coverage.update(vm_subnet_coverage(self.aws, rows))
            except SetupError as error:
                self.ui.explain(error.message)
            if len(coverage) < len(rows):
                self.ui.explain(tr('Some subnet counts are unknown. Check ec2:DescribeSubnets access and refresh, or verify the subnets manually.'))
            available = []
            for row in rows:
                if coverage.get(row['VpcId']) == {}:
                    excluded.append(tr('{0} · No available subnet with a free IPv4 address.', vpc_label(row)))
                else:
                    available.append(row)
            self.ui.explain(tr('Checked {0} · Selectable {1} · Excluded {2}', len(rows), len(available), len(excluded)))
            if excluded:
                self.ui.explain(tr('VPCs excluded for lack of available IPv4 subnets · {0}. Prepare subnets and refresh, or go back to change the Region.', len(excluded)))
            return available

        def vpc_label(row):
            name = name_of(row, default=None)
            if name is None:
                name_label = tr('Name tag not set')
            elif not name:
                name_label = tr('Name tag is empty')
            else:
                name_label = tr('Name tag {0}', name)
            zones = coverage.get(row['VpcId'])
            if not vm or zones == {}:
                return tr('VPC ID {0} · {1} · IPv4 CIDR {2}', row['VpcId'], name_label, row['CidrBlock'])
            hint = (tr('AZs {0} · Subnets {1}', len(zones), sum(zones.values())) if zones
                    else tr('Subnets unverified'))
            return f"{row['VpcId']} · {hint} · {name or name_label} · {row['CidrBlock']}"

        empty = tr('AWS returned no VPCs for account {0} in {1}. Verify the account and Region and confirm the target VPC exists there. After it is available, select Refresh.', account, region)
        while True:
            vpc = self.ui.choose(tr('Select VPC'), vpcs, vpc_label, lambda x: x['VpcId'],
                                 self.state.get('vpc'), empty_text='', check_details=excluded)
            try:
                validate_vpc(self.aws, vpc)
            except AWSReadError as error:
                failure = self.vpc_read_failure(error, caller=caller)
                self.ui.retry_after_error(tr('Could not verify DNS settings for VPC {0} in {1}', vpc['VpcId'], region), failure)
            except SetupError as error:
                self.ui.retry_after_error(tr('VPC {0} is not ready for deployment', vpc['VpcId']), error)
            else:
                break
        self.state['vpc'] = vpc
        zones = coverage.get(vpc['VpcId'])
        if zones:
            self._vm_coverage = {(account, region, vpc['VpcId']): len(zones)}
            self.ui.explain(tr('Candidate subnets by AZ · {0}', ', '.join(f'{key} × {zones[key]}' for key in sorted(zones))))
        self.ui.explain(tr('VPC {0} is available. DNS resolution and DNS hostnames are enabled.', vpc['VpcId']))

    def vpc_read_failure(self, error, *, caller=None, listing=False):
        region = self.aws.region
        identity_command = aws_command(region, 'sts', 'get-caller-identity', '--output', 'json')
        details = list(error.details)
        if caller:
            details.insert(0, tr('AWS account: {0} · Region: {1}', caller['Account'], region))
            if caller.get('Arn'):
                details.insert(1, tr('Caller ARN: {0}', caller['Arn']))
            details[:0] = [tr('Check the account and caller ARN with this read-only command.'), identity_command]
        if error.reason == 'denied' and error.action:
            reason = tr('AWS denied the query from the identity running the wizard.') + ' ' + tr('Required permission: {0}.', error.action)
            steps = [
                tr('1. Open another terminal with the same AWS CLI configuration. In the diagnostics, use the identity command to verify Account and Arn. If either differs from your deployment identity, restart the wizard with the correct configuration.'),
                tr('2. If the identity is correct, send the diagnostics to your AWS administrator. Ask them to check whether this identity can run {0} in {1}.', error.action, region),
            ]
        else:
            reason = error.message
            steps = list(error.recovery)
        if listing:
            next_action = tr('When the read-only command lists your VPC using the wizard’s AWS identity, return here, choose Retry, then select the VPC.')
        elif caller:
            next_action = tr('When the query returns the DNS setting, choose Retry and select the VPC again to verify both DNS settings.')
        else:
            next_action = tr('When the identity command shows the expected account and ARN, return here and choose Retry.')
        if error.reason == 'denied' and error.action:
            next_action = '3. ' + next_action
        return SetupError(reason, details=tuple(details), recovery=(*steps, next_action))

    def cluster_name(self):
        self.ui.explain(tr('Format: {0}', tr('Use 3–24 lowercase letters, digits or hyphens, starting with a letter.')))
        default = self.state.get('name', 'test-' + uuid.uuid4().hex[:8])
        name = self.ui.prompt(tr('Enter cluster name'), default)
        while not re.fullmatch(r'[a-z][a-z0-9-]{2,23}', name):
            self.ui.explain(tr('\nERROR: {0}\n', tr('Use 3–24 lowercase letters, digits or hyphens for the Kafka cluster name. Start with a lowercase letter, as in orders-test, then press Enter.')))
            name = self.ui.prompt(tr('Enter cluster name'), default, initial=name if name.isprintable() else '')
        self.state['name'] = name

    def peak(self):
        title = tr('Peak Kafka write rate in MiB/s')
        raw = self.ui.prompt(title, self.state.get('peak'))
        while True:
            try:
                peak = float(raw)
                if 0 < peak < float('inf'):
                    self.state['peak'] = peak
                    return
            except (ValueError, TypeError):
                pass
            self.ui.explain(tr('Kafka peak write rate must be a finite number greater than 0 in MiB/s. Enter the number alone, such as 50, then submit it again.'))
            initial = raw if isinstance(raw, str) and raw.isprintable() else ''
            raw = self.ui.prompt(title, initial=initial)

    def target(self):
        self.ui.show(tr('AutoMQ 5.5.6 | EC2 | 3 total nodes | UsageBased | ON_DEMAND | EBSWAL | SASL_PLAINTEXT:9102 | CPMK'))
        self.ui.confirm(tr('Schema Registry and metrics export are off. Table Topic is disabled. Continue with this first test story?'))

    def network(self):
        self.ui.show(tr('Choose the subnet where the single-AZ cluster will run.'))
        vpc = self.state['vpc']
        subnet = self.ui.choose(tr('Select single-AZ compute subnet'),
            lambda: self.aws.read('ec2', 'describe-subnets', '--filters', f'Name=vpc-id,Values={vpc["VpcId"]}')['Subnets'],
            lambda x: f'{name_of(x)} | {x["SubnetId"]} | {x["CidrBlock"]} | {x["AvailabilityZone"]} | free IPs: {x["AvailableIpAddressCount"]}',
            lambda x: x['SubnetId'], self.state.get('subnet'))
        self.state['subnet'] = subnet
        with operation(self.ui.show, tr('Checking: selected subnet and VPC DNS'), stage='network.subnet_dns'):
            self.state['network'] = validate_network(self.aws, vpc, subnet)
        self.ui.section(tr('Subnet checks'))
        self.ui.show(tr('PASS: VPC DNS enabled; subnet belongs to this VPC; {0} IPs available.', subnet["AvailableIpAddressCount"]))

    def instance_type(self):
        self.ui.show(tr('Choose an EBSWAL instance type available in the selected AZ.'))
        subnet = self.state['subnet']
        offerings = self.aws.read('ec2', 'describe-instance-type-offerings', '--location-type', 'availability-zone',
            '--filters', f'Name=location,Values={subnet["AvailabilityZone"]}', 'Name=instance-type,Values=r6i.large,r6in.large')['InstanceTypeOfferings']
        if not offerings:
            raise SetupError(tr('None of the supported instance types are offered in {0} for the selected Kafka subnet. Return to subnet selection and choose a subnet in an availability zone that offers a supported type.', subnet['AvailabilityZone']))
        self.state['instance_type'] = self.ui.choose(tr('Select instance type (catalog-supported EBSWAL types)'), lambda: offerings,
            lambda x: x['InstanceType'], lambda x: x['InstanceType'], {'InstanceType': self.state['instance_type']} if 'instance_type' in self.state else None, refresh=False)['InstanceType']
        images = self.aws.read('ec2', 'describe-images', '--filters', 'Name=name,Values=AutoMQ-automq-kafka-Prod-5.5.6-x86_64', 'Name=state,Values=available')['Images']
        if not images:
            raise SetupError(tr('The wizard could not find an available AutoMQ 5.5.6 x86_64 AMI in {0}. Ask your AWS administrator to check the account’s access to the release image in this Region, then retry once the image is visible.', self.aws.region))
        self.ui.section(tr('Resource checks'))
        self.ui.show(tr('PASS: Selected instance type is offered in this AZ; AutoMQ 5.5.6 AMI is accessible.'))

    def existing_console_subnet(self):
        self.ui.show(tr('Choose the existing Console subnet to check its S3 Gateway Endpoint association.'))
        self.state['console_subnet'] = self.ui.choose(tr('Existing Console subnet'),
            lambda: self.aws.read('ec2', 'describe-subnets', '--filters', f'Name=vpc-id,Values={self.state["vpc"]["VpcId"]}')['Subnets'],
            lambda x: f'{name_of(x)} | {x["SubnetId"]} | {x["CidrBlock"]} | {x["AvailabilityZone"]}',
            lambda x: x['SubnetId'], self.state.get('console_subnet'))

    def service_access(self):
        subnet_ids = [self.state['subnet']['SubnetId']]
        if self.state['console_mode'] == 'existing':
            subnet_ids.append(self.state['console_subnet']['SubnetId'])
        self.check_service_access(subnet_ids)

    def check_service_access(self, subnet_ids):
        self.state.pop('service_access', None)
        self.ui.explain(tr('Kafka stores messages in its S3 data bucket. The S3 operations bucket holds metrics and logs. An S3 gateway endpoint connects your selected subnets to S3.'))
        self.ui.explain(tr('The network preflight reads AWS configuration for the selected subnets. Use the report to verify access from the actual workload networks.'))
        vpc = self.state['vpc']['VpcId']
        diagnostics = section_directory(self.directory, 'diagnostics')
        policy_file = diagnostics / 's3-endpoint-policy-review.json'
        target = self.ui.preparation_target
        settling = False
        local_failed = False

        def observe(aws):
            result = None
            assessment = {'blockers': [], 'unverified': []}
            try:
                result = inspect_endpoints(aws, vpc, subnet_ids, self.state)
                if self.state.get('deploy_type') in ('IAAS', 'K8S'):
                    assessment = inspect_required_network(aws, self.state, result)
            except SetupError as error:
                assessment['blockers'].append({
                    'message': error.summary if isinstance(error, AWSReadError) else str(error),
                    'recovery': tr('The wizard could not finish verifying network access for VPC {0}. Ask your network administrator to help verify the failed check in this report, then choose Recheck network.', vpc),
                    'commands': [error.command] if isinstance(error, AWSReadError) and error.command else [],
                    'details': error.details[:1],
                })
                return result, assessment, False
            return result, assessment, True

        class BoundedReads:
            # Only exposes the same read interface and scope as the existing checks.
            def __init__(self, aws, budget):
                self.aws, self.budget, self.region = aws, budget, aws.region

            def read(self, service, action, *args):
                return self.aws.read(service, action, *args, timeout=self.budget.timeout())

        def probe(budget):
            result, assessment, complete = observe(BoundedReads(self.aws, budget))
            value = (result, assessment)
            if not complete or result is None:
                return Observation(State.UNKNOWN, value)
            pending = result['s3MissingRouteTables'] or any(
                issue.get('pendingS3Route') for issue in assessment['blockers'])
            # An explicit unrelated blocker or an endpoint in a terminal or
            # unknown state must not turn into a longer wait for a mutation.
            if any(not issue.get('pendingS3Route') for issue in assessment['blockers']):
                return Observation(State.FAILED, value)
            if any(row.get('state') not in ('pending', 'pendingAcceptance') for row in result['s3Unready']):
                return Observation(State.UNKNOWN, value)
            return Observation(State.PENDING if pending else State.READY, value)

        while True:
            command = None
            if settling:
                with operation(self.ui.show, tr('Waiting for AWS to update S3 routing'), stage='network.s3_route_update'):
                    outcome = wait(probe, Policy(90, 2, 15),
                                   on_progress=lambda progress: record_wait_progress('s3_route_propagation', progress))
                if outcome.last is not None and not (
                        outcome.state is State.TIMED_OUT and outcome.last.state is State.READY):
                    result, assessment = outcome.last.value
                else:
                    result = None
                    assessment = {'blockers': [], 'unverified': []}
                    assessment['blockers'].append({
                        'message': tr('The S3 route status could not be confirmed within the waiting period.'),
                        'recovery': tr('Recheck the selected VPC and subnet routes before continuing.'),
                        'commands': [], 'details': [],
                    })
                if outcome.state is State.TIMED_OUT:
                    self.ui.explain(tr('The S3 route status could not be confirmed within the waiting period.'))
                settling = False
            else:
                result, assessment, _ = observe(self.aws)
            if result is None:
                (diagnostics / 'prepare-s3-endpoint.sh').unlink(missing_ok=True)
                policy_file.unlink(missing_ok=True)
            else:
                if not vars(self).get('delivery'):
                    command = s3_command(diagnostics, self.state, result)
                missing = result['s3MissingRouteTables']
                if missing:
                    uncovered = [subnet for subnet, table in result['subnetRouteTables'].items() if table in missing]
                    waiting = ', '.join(endpoint['id'] + ' (' + endpoint['state'] + ')' for endpoint in result['s3Unready'])
                    recovery = tr('Connect these subnet route tables to an available S3 gateway endpoint, then recheck.')
                    if waiting:
                        recovery = tr('Wait for these S3 endpoints to become available or ask your network administrator to resolve their state: {0}.', waiting)
                    assessment['blockers'].insert(0, {
                        'message': tr('S3 route missing for these subnets: {0}', ', '.join(uncovered)),
                        'recovery': recovery,
                        'subnetIds': uncovered,
                        'commands': [aws_command(self.aws.region, 'ec2', 'describe-route-tables',
                                                 '--route-table-ids', *missing),
                                     aws_command(self.aws.region, 'ec2', 'describe-vpc-endpoints',
                                                 '--filters', f'Name=vpc-id,Values={vpc}')],
                    })
                write_private(policy_file, [
                    {'id': row['VpcEndpointId'], 'policy': row.get('PolicyDocument')}
                    for row in result['s3Gateways']
                ])
                if command:
                    assessment['s3Preparation'] = command
            from native_endpoint_rule import auto_plan, candidate, consent
            blockers = assessment['blockers']
            ingress = candidate(self.aws, self.state, blockers) if blockers and vars(self).get('delivery') else None
            planned = ingress and auto_plan(self.state)

            def record_network(rule=None):
                if rule:
                    assessment['plannedIngress'] = rule
                path = write_network_preflight(diagnostics, self.state, result or {}, assessment)
                if rule:
                    self.state['service_access'] = {k: v for k, v in result.items() if k != 'routeTables'}
                    self.state['service_access'].update(verification='pending-terraform', route53Ingress=rule,
                                                        preflightReport=path.name)
                return path

            report = record_network(ingress if planned else None)
            self.ui.show(tr('Network preflight report: {0}', report))
            if planned:
                return
            if not blockers:
                routes = result['subnetRouteTables']
                if assessment['unverified']:
                    self.ui.explain(tr('No blocking network issue was found. Review the remaining configuration checks in the report.'))
                elif self.state.get('deploy_type') in ('IAAS', 'K8S'):
                    self.ui.explain(tr('The required network configuration checks passed. Runtime connectivity still needs verification.'))
                self.ui.explain(tr('S3 routing check passed for all selected subnets ({0}).', len(routes)))
                if any(not unrestricted_s3_policy(row.get('PolicyDocument')) for row in result['s3Gateways']
                       if set(routes.values()).intersection(row.get('RouteTableIds', []))):
                    self.ui.explain(tr('Review the S3 endpoint policy in {0}. It must allow access to the data bucket and the operations bucket.', policy_file))
                self.ui.explain(egress_impact(result))
                self.state['service_access'] = {
                    key: value for key, value in result.items() if key != 'routeTables'
                }
                self.state['service_access'].update(verification='configuration-checked', preflightReport=report.name)
                return

            self.ui.show_error(tr('Blocked · Resolve deployment network issues'), SetupError(
                '\n'.join(issue['message'] for issue in blockers),
                recovery=tuple(dict.fromkeys(issue['recovery'] for issue in blockers))), expand=False)
            local_repair = bool(command and target)
            controls = []
            if local_repair:
                controls.extend((tr('local. Let the wizard repair S3 routing and recheck the network'), tr('manual. View the S3 repair command')))
            elif command:
                self.ui.show(tr('Run file: bash {0}', shlex.quote(str(command))))
            if result is None and self.ui.manual_available:
                controls.append(tr('m. Verify network configuration manually'))
            controls.append(tr('r. Recheck network'))
            shortcuts = (tr('d. View network details'),)
            affected = {subnet for issue in blockers for subnet in issue.get('subnetIds', ())}
            console_node = 'console_eks_subnets' if self.state.get('console_eks_subnets') else 'console_subnet'
            recovery_steps = {
                's': (console_node, self.state.get('console_eks_subnets') or [self.state.get('console_subnet', {})],
                      tr('s. Choose different Console subnets')),
                'k': ('network', self.state.get('subnets') or [self.state.get('subnet', {})],
                      tr('k. Choose different Kafka subnets')),
            }
            destinations = {}
            for key, (node, subnets, label) in recovery_steps.items():
                if node in self.nodes and self.enabled_step(node) and affected.intersection(
                        subnet.get('SubnetId') for subnet in subnets):
                    controls.append(label)
                    destinations[key] = node

            if ingress:
                controls.append(tr('tf. Allow this Console through Terraform (TCP 443)'))
            elif any('consoleEndpoint' in issue for issue in blockers):
                self.ui.explain(tr('Ask the endpoint owner to check TCP 443. Separate rules require a single dedicated group, verified ownership and ec2:DescribeNetworkInterfaces. Resolve other blockers first.'))
            action_title = tr('Review network requirements') if local_repair else tr('Next action')
            while True:
                if self.ui.forms:
                    actions = controls if destinations else [*controls, tr('b. Back')]
                    action = self.ui.form_action(action_title, actions, shortcuts=shortcuts,
                                                 current='local' if local_repair and not local_failed else 'r')
                else:
                    self.ui.section(action_title)
                    action = self.ui.prompt(action_title, actions=(*controls, *shortcuts), remember=False)
                if action == 'tf' and ingress:
                    if not self.ui.confirm_dialog(tr('Plan a separate endpoint rule?'), consent(ingress),
                                                  accept=tr('Owner permits a separate rule. Add to plan'),
                                                  decline=tr('Back to network checks')):
                        continue
                    record_network(ingress)
                    self.ui.explain(tr('Rule planned only. Return to the network check to change this choice.'))
                    return
                if action == 'r':
                    local_failed = False
                    break
                if action == 'b':
                    raise Back()
                if action in destinations:
                    raise Back(target=destinations[action])
                if action == 'm' and result is None and self.ui.manual_available:
                    raise ManualEntry()
                if action == 'local' and local_repair:
                    self.ui.explain(tr('Route tables to add · {0}', ', '.join(result['s3MissingRouteTables'])))
                    if result['s3Gateways']:
                        self.ui.explain(tr('The script adds these route tables to S3 Gateway Endpoint {0}. Other subnets that use these tables also receive the S3 route.',
                                           result['s3Gateways'][0]['VpcEndpointId']))
                        self.ui.explain(tr('The installation AWS identity needs ec2:ModifyVpcEndpoint for this change.'))
                    else:
                        self.ui.explain(tr('The script creates an S3 Gateway Endpoint in VPC {0} and associates the listed route tables. Other subnets that use these tables also receive the S3 route.', vpc))
                        self.ui.explain(tr('The installation AWS identity needs ec2:CreateVpcEndpoint and ec2:CreateTags for this change.'))
                    if len(blockers) > 1:
                        self.ui.explain(tr('This repair covers S3 routing. The wizard will check the other findings again before continuing.'))
                    execution = self.ui.run_preparation_here(command, target)
                    if execution is not None:
                        local_failed = not execution
                        settling = bool(execution)
                        break
                    continue
                if action == 'manual' and local_repair:
                    self.ui.section(tr('S3 repair command'))
                    self.ui.show(tr('Run file: bash {0}', shlex.quote(str(command))))
                    self.ui.show(command.read_text().rstrip())
                if action == 'd':
                    if result is not None:
                        self.show_service_access_details(result, policy_file)
                    self.show_network_findings([*blockers, *assessment['unverified']])
                    self.ui.show(tr('Network preflight report: {0}', report))

    def show_network_findings(self, issues):
        for issue in issues:
            self.ui.explain(issue['message'])
            self.ui.explain(issue['recovery'])
            for line in issue.get('details', ()):
                self.ui.show(line)
            for command in issue['commands']:
                self.ui.show(command)

    def show_service_access_details(self, result, policy_file):
        self.ui.section(tr('How this network affects the deployment'))
        self.ui.explain(tr('An active gateway endpoint route carries same-Region S3 traffic. Bucket and endpoint policies still need to allow data and operations bucket access.'))
        self.ui.explain(egress_impact(result))
        self.ui.explain(tr('These routes affect outbound requests to AWS management APIs. Kafka client access depends on the listeners, load balancer and inbound network rules.'))
        if any(row['service'] == 'EKS' for row in result['interfaces']):
            self.ui.explain(tr('The EKS service endpoint handles AWS management calls. The cluster’s Kubernetes API has separate public and private access settings.'))

        private, outbound = [], []
        for service in result['interfaces']:
            if any(endpoint['state'] == 'available' and endpoint['privateDnsEnabled'] for endpoint in service['endpoints']):
                private.append(service)
            else:
                outbound.append(service)
        if private:
            self.ui.section(tr('AWS APIs with private DNS configured'))
            for service in private:
                self.ui.explain(tr('{0} · {1}', service['service'], interface_endpoint_use(service['service'])))
        if outbound:
            self.ui.section(tr('AWS APIs that need a reachable outbound path'))
            self.ui.explain(tr('The guide found no available interface endpoint with private DNS for these APIs. If the API is unreachable from the workload network, the listed operation may fail.'))
            for service in outbound:
                self.ui.explain(tr('{0} · {1}', service['service'], interface_endpoint_use(service['service'])))
            self.ui.explain(tr('For AWS APIs without a required interface endpoint, verify that your network policy allows HTTPS to their public endpoints.'))
        if any(service['endpoints'] for service in outbound):
            self.ui.explain(tr('Some interface endpoints already exist. Check their status and private DNS below before creating another endpoint.'))
        self.ui.explain(tr('Verify the required APIs from the workload networks. If access fails, ask the network team to check DNS, outbound HTTPS and the endpoint security groups.'))

        self.ui.section(tr('Observed routes and endpoints'))
        for subnet, table in result['subnetRouteTables'].items():
            self.ui.show(f'{subnet} → {table}')
        for table, route in result['defaultIpv4Routes'].items():
            self.ui.show(tr('{0} · Default IPv4 target: {1}', table, route['target'] or tr('No active default route')))
        for endpoint in result['s3Gateways']:
            self.ui.show(tr('Available: {0} | route tables: {1}', endpoint['VpcEndpointId'], ', '.join(endpoint.get('RouteTableIds', []))))
        self.ui.show(tr('Endpoint policies for review: {0}', policy_file))
        for service in result['interfaces']:
            for endpoint in service['endpoints']:
                dns = tr('Enabled') if endpoint['privateDnsEnabled'] else tr('Disabled')
                self.ui.explain(tr('{0}: {1} · Status: {2} · Private DNS: {3}', service['service'], endpoint['id'], endpoint['state'], dns))

    def dns(self):
        from certificates import supports_wildcard_zone

        requires_wildcard = 'tls' in self.state.get('transport', [])
        vpc = self.state['vpc']['VpcId']
        region = self.aws.region
        account = self.state.get('account')
        new_zone_name = private_zone_name(self.state)
        receipt = (self.directory / 'private-zone-receipts' / f'{private_zone_reference(region, self.state)}.json'
                   if account else None)
        self.ui.explain(tr('Kafka needs a Route 53 private hosted zone associated with the selected VPC.'))
        if requires_wildcard:
            self.ui.explain(tr('TLS needs a zone with at least two labels, such as kafka.example.internal, so broker wildcard names can be verified.'))

        def cmp_managed(zone_tags):
            return any(tag['Key'] == 'automqVendor' and tag['Value'] == 'automq' for tag in zone_tags)

        tag_diagnostics = []

        def fetch_zones():
            tag_diagnostics.clear()
            rows = self.aws.read('route53', 'list-hosted-zones-by-vpc', '--vpc-id', vpc,
                                 '--vpc-region', region)['HostedZoneSummaries']
            from candidate_filter import inventory
            def reason(row):
                owner = row.get('Owner', {})
                if owner.get('OwningService'):
                    return tr('Zone managed by an AWS service')
                if account and owner.get('OwningAccount', account) != account:
                    return tr('Zone owned by another account')
                if requires_wildcard and not supports_wildcard_zone(row['Name']):
                    return tr('Zone name cannot support a TLS wildcard')
                if cmp_managed(zone_tags.get(zone_id(row), [])):
                    return tr('AutoMQ-managed zone')
            def zone_id(row):
                return row['HostedZoneId'].split('/')[-1]
            zone_tags = {}
            zone_ids = [zone_id(row) for row in rows if not reason(row)]
            tag_error = None
            for start in range(0, len(zone_ids), 10):  # Route 53 allows 10 IDs per request.
                try:
                    batch = self.aws.read('route53', 'list-tags-for-resources', '--resource-type', 'hostedzone',
                                          '--resource-ids', *zone_ids[start:start + 10])['ResourceTagSets']
                except AWSReadError as error:
                    tag_error = error
                    if error.code in ('AccessDenied', 'AccessDeniedException'):
                        break
                    continue
                zone_tags.update((item['ResourceId'], item.get('Tags', [])) for item in batch)
            if tag_error:
                self.ui.explain(tr('Some hosted zone tags could not be checked in bulk. The guide will check the selected zone individually.'))
                tag_diagnostics.extend(tag_error.details)

            options = []
            created_zone_id = self.created_private_zone(receipt)
            eligible = inventory(self.ui, rows, reason, unknown=lambda row: zone_id(row) not in zone_tags
                                 or not row.get('Owner', {}).get('OwningAccount'))
            for row in eligible:
                identifier = zone_id(row)
                domain = row['Name'].rstrip('.').lower()
                if identifier == created_zone_id:
                    rank, note = -1, tr('Created by this guide')
                elif domain == 'automq.private' or domain.endswith('.automq.private'):
                    rank, note = 3, tr('AutoMQ default domain. Verify its purpose before reuse.')
                elif domain == new_zone_name:
                    rank, note = 0, tr('Matches this Kafka cluster name')
                    if identifier not in zone_tags:
                        note += ' · ' + tr('Tags to verify after selection')
                elif identifier not in zone_tags:
                    rank, note = 2, tr('Tags to verify after selection')
                else:
                    rank, note = 1, ''
                label = f'{row["Name"]} | {row["HostedZoneId"]}'
                options.append((rank, label, {**row, 'label': label + (f' · {note}' if note else '')}))
            return [row for _, _, row in sorted(options, key=lambda option: option[:2])]

        native = vars(self).get('delivery')
        while True:
            action = 'reuse'
            if not native:
                choices = [('reuse', tr('Reuse an existing private hosted zone')),
                           ('create', tr('Have the wizard create a private hosted zone'))]
                action, _ = self.ui.choose(tr('How should Kafka get a private hosted zone?'), lambda: choices,
                                           lambda row: row[1], lambda row: row[0], choices[0], refresh=False)
            created = None
            if action == 'create':
                if not self.prepare_private_zone(receipt):
                    raise RetryNode()
                created = self.created_private_zone(receipt)
            if created:
                zone = {'HostedZoneId': created}
                break
            try:
                zone = self.ui.choose(
                    tr('Select private hosted zone'), fetch_zones, lambda row: row['label'], lambda row: row['HostedZoneId'],
                    require_selection=bool(self.state.get('resource_strategy')),
                    check_details=tag_diagnostics,
                    empty_text=tr('Go back to create a dedicated private zone at deployment, or refresh after your administrator associates a zone with this VPC.')
                    if vars(self).get('delivery') else tr('No private hosted zones are available. Go back to create one or select another VPC.'))
            except Back:
                if native:
                    raise
                continue
            break
        owner_account = zone.get('Owner', {}).get('OwningAccount', account)
        if account and owner_account != account:
            raise SetupError(tr('This zone belongs to AWS account {0}. Choose or create a private hosted zone in account {1} for this deployment.', owner_account, account))
        detail = self.aws.read('route53', 'get-hosted-zone', '--id', zone['HostedZoneId'])
        zone_id = zone['HostedZoneId'].split('/')[-1]
        if not detail['HostedZone']['Config']['PrivateZone'] or not any(v['VPCId'] == vpc and v['VPCRegion'] == region for v in detail.get('VPCs', [])):
            raise SetupError(tr('Hosted zone {0} is not a private zone associated with VPC {1} in {2}. Choose an associated private zone, or ask your DNS administrator to verify the association and refresh the list.',
                                zone_id, vpc, region))
        zone_tags = self.aws.read('route53', 'list-tags-for-resource', '--resource-type', 'hostedzone',
                                  '--resource-id', zone_id)['ResourceTagSet']['Tags']
        if cmp_managed(zone_tags):
            raise SetupError(tr('Hosted zone {0} is tagged as managed by AutoMQ. To give this deployment its own DNS records, choose an existing private zone you manage or use the option to create one.', zone_id))
        if requires_wildcard and not supports_wildcard_zone(detail['HostedZone']['Name']):
            raise SetupError(tr('For TLS, choose a private DNS zone with at least two labels, such as kafka.example.internal.'))
        self.state['zone'] = detail['HostedZone']

    @staticmethod
    def created_private_zone(receipt):
        if receipt is None:
            return None
        try:
            return json.loads(receipt.read_text())['hostedZoneId']
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            return None

    def prepare_private_zone(self, receipt):
        if vars(self).get('delivery'):
            raise SetupError(tr('This Terraform bundle uses an existing private hosted zone. Ask your network administrator to associate it with this VPC, then select it here.'))
        state = self.state
        domain, account = private_zone_name(state), state['account']
        vpc, region = state['vpc']['VpcId'], self.aws.region
        zone_id = self.created_private_zone(receipt)
        self.ui.explain(tr('Private hosted zone: {0} · AWS account: {1} · VPC: {2} · Region: {3}', domain, account, vpc, region))
        self.ui.explain(tr('The AWS identity running this command needs write access for the Route 53 changes. The wizard’s discovery policy only grants read access.'))
        options = [
            ('create', tr('Tag the Route 53 private hosted zone using this AWS identity') if zone_id else tr('Create the Route 53 private hosted zone using this AWS identity')),
            ('copy', tr('Show the Route 53 command to share with an administrator')),
        ]
        try:
            action, _ = self.ui.choose(tr('Create a Kafka private hosted zone'), lambda: options,
                                        lambda row: row[1], lambda row: row[0], refresh=False)
        except Back:
            return False
        if action == 'create':
            try:
                caller = self.aws.read('sts', 'get-caller-identity')
                if caller['Account'] != account:
                    raise SetupError(tr('The current AWS CLI identity belongs to account {0}. This VPC and hosted zone require account {1}. Restart the wizard with that AWS identity or give the preparation command to its administrator.', caller['Account'], account))
                if caller.get('Arn'):
                    self.ui.explain(tr('Caller ARN: {0}', caller['Arn']))
                vpcs = self.aws.read('ec2', 'describe-vpcs', '--vpc-ids', vpc)['Vpcs']
                if not any(item['VpcId'] == vpc and item['State'] == 'available' for item in vpcs):
                    raise SetupError(tr('VPC {0} is unavailable in {1}. Go back and select an available VPC.', vpc, region))
                self.ui.confirm(tr('After you confirm, the wizard uses the current AWS identity to tag private hosted zone {0}.', zone_id)
                                if zone_id else tr('After you confirm, the wizard uses the current AWS identity to create the Route 53 private hosted zone {0}, associate it with VPC {1}, and apply ownership tags.', domain, vpc))
                if not zone_id:
                    zone_id = self.create_private_zone_in_aws()
                    if not zone_id:
                        return True
                    write_private(receipt, {'hostedZoneId': zone_id, 'domain': domain, 'account': account,
                                            'vpcId': vpc, 'region': region}, track=False)
                    self.ui.show(tr('Created private hosted zone {0}. ID: {1}. Receipt: {2}', domain, zone_id, receipt))
                self.aws.tag_hosted_zone(state['name'], zone_id)
                return True
            except RetryNode:
                return False
            except SetupError as error:
                self.ui.show(str(error))
                if zone_id:
                    self.ui.explain(tr('Private hosted zone {0} exists. The wizard could not confirm its ownership tags. Use the handoff command to finish tagging this zone and then refresh the list.', zone_id))
                elif isinstance(error, AWSWriteError):
                    if error.code in ('AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation'):
                        self.ui.explain(tr('Ask the AWS administrator to check route53:CreateHostedZone and the permission to associate VPC {0}. After the command returns a hosted zone ID, refresh the list and select the zone.', vpc))
                    else:
                        self.ui.explain(tr('The wizard could not confirm that Route 53 created {0}. Check the private hosted zones associated with VPC {1} before trying again. The wizard keeps the same request identifier for retries.', domain, vpc))
        self.ui.explain(tr('Share this command with an administrator of AWS account {0}.', account))
        execution_policy = self.directory / 'prepare-private-zone-policy.json'
        write_private(execution_policy, zone_execution_policy(state, zone_id=zone_id))
        self.ui.explain(tr('One-time execution permissions for the administrator: {0}', execution_policy))
        if not zone_id:
            self.ui.explain(tr('The policy limits zone creation to the selected VPC. Because Route 53 assigns the zone ID during creation, this policy allows tagging hosted zones in the executing AWS account.'))
        return self.ui.preparation(zone_commands(self.directory, state, zone_id=zone_id),
                                   handoff=True, execution='handoff') == 'r'

    def create_private_zone_in_aws(self):
        try:
            return self.aws.create_hosted_zone(self.state).split('/')[-1]
        except AWSWriteError as error:
            if error.code not in ('ConflictingDomainExists', 'HostedZoneAlreadyExists'):
                raise
            region, state = self.aws.region, self.state
            domain, vpc = private_zone_name(state), state['vpc']['VpcId']
            rows = self.aws.read('route53', 'list-hosted-zones-by-vpc', '--vpc-id', vpc,
                                 '--vpc-region', region)['HostedZoneSummaries']
            for row in rows:
                if row['Name'].rstrip('.').lower() == domain and row.get('Owner', {}).get('OwningAccount') == state['account']:
                    zone = self.aws.read('route53', 'get-hosted-zone', '--id', row['HostedZoneId'])['HostedZone']
                    if zone.get('CallerReference') == private_zone_reference(region, state):
                        return zone['Id'].split('/')[-1]
            self.ui.explain(tr('A private hosted zone named {0} already exists. Refresh the list and select it if you manage it, or go back and choose a different Kafka cluster name.', domain))
            return None

    def confirm_deferred_permissions(self, message):
        self.ui.confirm(message + '\n\n' + tr('Confirm to save this choice. At Review and prepare the deployment, the wizard saves prepare-deployment.sh in the deployment-preparation folder. Apply the permissions then by running the script from a machine with deployment access, or give that folder to your AWS administrator.'))

    def data_bucket(self):
        self.confirm_deferred_permissions(tr('AutoMQ Console will create and tag the Kafka data bucket when it creates the cluster. The deployment plan includes permissions for Console to manage buckets named automq-data-* and for Kafka to read and write objects in those buckets.'))

    def cluster_sg(self):
        self.ui.confirm(tr('Cluster SG: CMP creates and manages it. Console Policy needs CreateSecurityGroup, ingress/egress and tag permissions. SASL_PLAINTEXT uses TCP 9102; internal rules use the VPC CIDR. Confirm CMP management.'))

    def console_source(self):
        cidr = self.ui.prompt(tr('Allowed IPv4 CIDR for Console access'),
                              self.state.get('console_source', self.state['vpc']['CidrBlock']))
        try:
            network = ipaddress.ip_network(cidr, strict=True)
        except ValueError:
            raise SetupError(tr('Use an IPv4 network in CIDR format for Console access, such as 10.20.30.0/24 for a network or 192.0.2.10/32 for one host. Enter the network address when specifying a range.')) from None
        if network.version != 4 or network.prefixlen == 0:
            raise SetupError(tr('Console access needs a specific IPv4 CIDR. Enter the management network or a single host with /32. Access from all IPv4 addresses (0.0.0.0/0) is blocked.'))
        self.state['console_source'] = cidr

    def console_sg(self):
        cidr = self.state['console_source']
        def prepare_sg():
            region, name = self.aws.region, 'automq-setup-' + self.state['name'] + '-console-sg'
            spec = [{'ResourceType': 'security-group', 'Tags': [{'Key': 'Name', 'Value': name}] + tags(self.state['name'], 'console-sg')}]
            write_private(self.directory / 'console-sg-tags.json', spec)
            create = aws_command(region, 'ec2', 'create-security-group', '--group-name', name, '--description', 'AutoMQ Console test access',
                                 '--vpc-id', self.state['vpc']['VpcId'], '--tag-specifications', 'file://console-sg-tags.json', '--query', 'GroupId', '--output', 'text')
            lines = ['#!/usr/bin/env bash', 'set -euo pipefail', 'cd -- "$(dirname -- "$0")"', 'SETUP_SG_ID=$(' + create + ')']
            for port in [22, 8080]:
                lines.append(aws_command(region, 'ec2', 'authorize-security-group-ingress', '--protocol', 'tcp', '--port', str(port), '--cidr', cidr) + ' --group-id "$SETUP_SG_ID"')
            lines.append('printf "%s\\n" "$SETUP_SG_ID"')
            path = self.directory / 'prepare-console-sg.sh'
            write_private(path, '\n'.join(lines) + '\n')
            return path
        def candidates():
            from candidate_filter import security_groups
            vpc = self.state['vpc']['VpcId']
            rows = self.aws.read('ec2', 'describe-security-groups', '--filters', f'Name=vpc-id,Values={vpc}')['SecurityGroups']
            return security_groups(self.ui, rows, vpc, [(22, cidr), (8080, cidr)], single=True)
        sg = self.ui.choose(tr('Select Console security group'), candidates,
            lambda x: f'{x["GroupName"]} | {x["GroupId"]}', lambda x: x['GroupId'], self.state.get('console_security_group'),
            require_selection=bool(vars(self).get('delivery')),
            prepare=None if vars(self).get('delivery') else prepare_sg, prepare_label=tr('c. Have the wizard create a Console security group'))
        with operation(self.ui.show, tr('Checking: Console security group rules'), stage='network.console_security_group'):
            validate_console_sg(sg, self.state['vpc']['VpcId'], cidr)
        self.ui.explain(tr('Security group {0} passed the Console rule checks. After installation, open Console from the management network on TCP 8080 or through an SSH tunnel.', sg['GroupId']))
        self.state['console_security_group'] = sg

    def console_key(self, key=None, *, key_only=False):
        if key is None:
            previous = self.state.get('console_key_pair', {})
            key = self.ui.choose(tr('Select SSH key pair (private key stays with you)'), lambda: self.aws.read('ec2', 'describe-key-pairs')['KeyPairs'],
                lambda x: f'{x["KeyName"]} | {x["KeyPairId"]}', lambda x: x['KeyName'],
                previous if previous.get('KeyName') and not previous.get('CreateAtInstall') else None,
                require_selection=bool(vars(self).get('delivery')),
                empty_text=tr('AWS returned no EC2 key pairs in {0}. Press Esc and choose to let the wizard create one, or refresh after a key pair is available.', self.aws.region))
        if key_only:
            self.state['console_key_pair'] = key
            return
        ami_id = self.aws.read('ssm', 'get-parameter', '--name', '/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64')['Parameter']['Value']
        images = self.aws.read('ec2', 'describe-images', '--image-ids', ami_id)['Images']
        ami = images[0] if images else {}
        if ami.get('Architecture') != 'x86_64' or ami.get('State') != 'available':
            raise SetupError(tr('The wizard could not verify Console AMI {0} as available and x86_64 in {1}. Ask the EC2 administrator to check that the AMI is visible, available, and x86_64, then retry this step.',
                                ami_id, self.aws.region))
        self.verify_console_instance_type(self.state['subnet'])
        self.state.update(console_key_pair=key, console_ami=ami)

    def verify_console_instance_type(self, subnet):
        offerings = self.aws.read('ec2', 'describe-instance-type-offerings', '--location-type', 'availability-zone', '--filters',
            f'Name=location,Values={subnet["AvailabilityZone"]}', f'Name=instance-type,Values={CONSOLE_EC2_INSTANCE_TYPE}')['InstanceTypeOfferings']
        if not offerings:
            raise SetupError(tr('AWS does not list {0} in {1}, the availability zone of the selected Console subnet. Return to Console subnet selection and choose a subnet in an availability zone that offers {0}.',
                                CONSOLE_EC2_INSTANCE_TYPE, subnet['AvailabilityZone']))

    def _console_login_draft(self):
        state = self.state
        home = state.get('home', {})
        scope = ('private-console-login', home.get('environmentId'), home.get('region'),
                 state.get('account'), state.get('console_deploy'), state.get('console_eks', {}).get('arn'))
        draft = self.input_drafts.setdefault(scope, {})
        password = state.get('console_password') or state.get('console_config', {}).get('password')
        if password:
            draft['private', 'initial-password'] = password
        return draft

    def console_password(self):
        self._fixed_step = True
        draft = self._console_login_draft()
        key = ('private', 'initial-password')
        if key not in draft:
            draft[key] = generate_initial_password()
            self.ui.explain(tr('The wizard generated an initial password for admin. Change it when you first sign in.'))
        else:
            self.ui.explain(tr('The wizard kept the initial password for admin. Change it when you first sign in.'))
        password = self.state['console_password'] = draft[key]
        if self.state.get('console_deploy', 'IAAS') == 'IAAS':
            self.state['console_config'] = {'security_group': self.state['console_security_group'],
                                            'key_name': self.state['console_key_pair']['KeyName'],
                                            'ami': self.state['console_ami'], 'password': password}

    def identity(self, key, purpose, *, allow_create=True):
        existing_console = key == 'console_role' and self.state.get('console_mode') == 'existing'
        prepare = None
        if existing_console:
            self.ui.explain(tr('Select the IAM role already used by your AutoMQ Console.'))
        elif allow_create:
            self.ui.explain(tr('Select an IAM role with an EC2 instance profile, or open the preparation command to create both.'))
            prepare = lambda: role_commands(self.directory, self.aws.region, self.state['name'], purpose)
        else:
            self.ui.explain(tr('Select the existing IAM role for this workload. It must allow EC2 to assume it and have an instance profile.'))
        def candidates():
            from core import ec2_trust
            from candidate_filter import inventory
            roles = self.aws.read('iam', 'list-roles')['Roles']
            kafka_role = (self.state.get('cluster_role', {}).get('Arn')
                          if key == 'console_role' and self.state.get('deploy_type') == 'K8S' else None)

            def reason(role):
                if kafka_role and role['Arn'] == kafka_role:
                    return tr('Already used by Kafka')
                if not existing_console and ec2_trust(role) is False:
                    return tr('Missing explicit EC2 trust')

            return inventory(self.ui, roles, reason,
                             unknown=lambda role: not existing_console and ec2_trust(role) is None)
        role = self.ui.choose(tr('Select Role'), candidates,
            lambda x: f'{x["RoleName"]} | {x["Arn"]}', lambda x: x['RoleName'], self.state.get(key),
            require_selection=bool(vars(self).get('delivery')),
            prepare=prepare, prepare_label=tr('c. Create an IAM role and EC2 instance profile'))
        # Re-read only the selected Role; list attributes are not a validation result.
        role = self.aws.read('iam', 'get-role', '--role-name', role['RoleName'])['Role']
        if not existing_console:
            with operation(self.ui.show, tr('Checking: Role trust and instance profile'), stage='iam.role_and_instance_profile'):
                self.state[key + '_profile'] = validate_role(self.aws, role, self.ui.show)
        self.state[key] = role

    def cluster_identity(self):
        self.identity('cluster_role', 'cluster-role')
        cluster, _ = policies(self.state)
        write_private(self.directory / 'cluster-role-policy-review.json', cluster)
        self.ui.section(tr('Required AutoMQ Cluster Role Policy'))
        self.ui.confirm(tr('This policy gives Kafka access to its data bucket and the AWS resources you enabled. Apply it with the authorization script before creating the cluster.'),
                        details=lambda: self.ui.show(json.dumps(cluster, indent=2)))

    def console_identity(self):
        self.identity('console_role', 'console-role')
        arns = []
        for key in ['cluster_role', 'console_role']:
            arns += [p['PolicyArn'] for p in self.aws.read('iam', 'list-attached-role-policies', '--role-name', self.state[key]['RoleName'])['AttachedPolicies']]
        self.state['attached_policies'] = sorted(set(arns))
        _, console = policies(self.state)
        write_private(self.directory / 'console-role-policy-review.json', console)
        self.ui.section(tr('Required Console Role Policy'))
        self.ui.confirm(tr('This policy lets Console create and manage the resources selected in this guide. Apply the generated authorization script before using Console to create Kafka.'),
                        details=lambda: self.ui.show(json.dumps(console, indent=2)))

    def review(self):
        self.ui.show(tr('Cluster: {0}; VPC: {1}; subnet: {2}', self.state["name"], self.state["vpc"]["VpcId"], self.state["subnet"]["SubnetId"]))
        self.ui.confirm(tr('Confirm this plan. Final files contain exact resource identifiers. Creating the cluster is a later Console operation.'))
        if self.state['console_mode'] == 'new':
            self.state['api_credentials'] = new_api_credentials()
            generate_console(self.directory, self.state)
        files = export(self.directory, self.state)
        self.ui.show(tr('Created cluster-request.json and review.json in {0}.', self.directory))
        self.ui.show(tr('Before executing curl: wait for Home ACTIVE and verify UsageBased subscription/trial availability. These are separate prerequisites; the guide has not checked them.'))
        for path in files:
            self.ui.show(tr('Authorization command (execute yourself): bash {0}', path))
        self.ui.show(tr('Existing Console: fill cmp-credentials.json. Run generate-curl.sh locally with the Console URL as seen from the execution machine and a new output directory. Transfer only that signed bundle, then run its create-cluster.sh in the Console network. Generation sends no request.'))


def print_quick_start(language):
    from deployment_files import wizard_command

    command = wizard_command()
    if getattr(sys, 'frozen', False) and Path(command[0]).parent == Path.cwd():
        command[0] = './' + Path(command[0]).name
    localized_command = [*command, '--lang', language] if language != 'en' else command
    directory = './automq-deployment'
    examples = (
        (tr('Start a new setup'), ['--output', directory]),
        (tr('Resume setup or deployment'), ['--deploy-from', directory]),
        (tr('Export ordinary Terraform variables (offline)'), ['--terraform-handoff', './automq-terraform-handoff']),
        (tr('Open Console in a browser'), ['--open-console-from', directory]),
        (tr('Uninstall this deployment'), ['--cleanup-from', directory]),
        (tr('Show all options'), ['--help']),
    )
    print(tr('AutoMQ setup on AWS'))
    print()
    print(tr('Start setup with a new output folder. To resume or manage a deployment, use its original output folder.'))
    print(setup_language_guidance())
    for label, flags in examples:
        print(f'\n{label}\n  {shlex.join([*localized_command, *flags])}')


def main(argv=None):
    language_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    language_parser.add_argument('--lang', choices=LANGUAGES, default='en')
    language, remaining = language_parser.parse_known_args(argv)
    with use_language(language.lang):
        if not remaining:
            print_quick_start(language.lang)
            return 0
        parser = argparse.ArgumentParser(description=tr(__doc__), add_help=False, allow_abbrev=False)
        options = parser.add_argument_group(tr('Options'))
        options.add_argument('-h', '--help', action='help', help=tr('Show this help message and exit.'))
        options.add_argument('--lang', choices=LANGUAGES, default='en', help=tr('Interface language at launch (default: en; fixed during a run)'))
        options.add_argument('--ui', choices=('auto', 'huh', 'plain'), default='auto',
                             help=tr('Terminal forms (default: auto)'))
        mode = options.add_mutually_exclusive_group(required=True)
        mode.add_argument('--output', help=tr('Start in a new local output folder or resume its unfinished configuration'))
        mode.add_argument('--check-ready-from', type=Path, help=tr('Check only the recorded Kafka deployment. Do not apply or send messages.'))
        mode.add_argument('--deploy-from', type=Path, help=tr('Resume configuration or continue deployment from the saved output folder'))
        mode.add_argument('--cleanup-from', type=Path, help=tr('Review remaining wizard resources together and confirm uninstall once. Keep S3 data and shared resources.'))
        mode.add_argument('--check-console-ssh', type=Path, help=tr('Check SSH access to the original EC2 Console without deploying'))
        mode.add_argument('--verify-from', type=Path, help=tr('Verify Kafka independently from the original deployment folder'))
        options.add_argument('--with-verification', action='store_true',
                             help=tr('Ask in advance about a post-deployment message test. Requires --deploy-from and separate test access.'))
        options.add_argument('--verification-client', choices=('auto', 'custom'),
                             help=tr('For a new independent check, use the built-in client or supply an approved client without replacing a saved one.'))
        options.add_argument('--verification-action', choices=('run', 'retry', 'status', 'cleanup'),
                             help=tr('Run a client check, retry, inspect its report or clean up only the verification resources'))
        options.add_argument('--run-id', help=tr('Verification run ID for status, retry or cleanup'))
        mode.add_argument('--open-console-from', type=Path, help=tr('Check and open Console in a browser from a saved deployment folder'))
        mode.add_argument('--terraform-native-deploy', type=Path, help=tr('Review and install a native phase or ordered bundle on prepared targets'))
        mode.add_argument('--terraform-native-resume', type=Path, help=tr('Resume a saved native Terraform plan without replanning'))
        mode.add_argument('--terraform-native-uninstall', type=Path, help=tr('Review and uninstall a recorded native phase or ordered bundle'))
        mode.add_argument('--terraform-native-status', type=Path, help=tr('Check the local native Terraform lifecycle record'))
        mode.add_argument('--terraform-native-check', type=Path, help=tr('Check an exported native Terraform phase and local version metadata'))
        mode.add_argument('--terraform-native-bundle', type=Path, help=tr('Export the reviewed native deployment bundle into a new folder'))
        mode.add_argument('--terraform-native-console-package', type=Path, help=tr('Export a native Console phase from the original reviewed configuration'))
        mode.add_argument('--terraform-native-package', type=Path, help=tr('Export a native Terraform Kafka phase into a new folder (prepared target required)'))
        mode.add_argument('--terraform-handoff', type=Path, help=tr('Export ordinary Terraform variables into a new folder (offline; not a deployment package)'))
        options.add_argument('--terraform-console-ssh-key', type=Path, help=argparse.SUPPRESS)
        options.add_argument('--terraform-console-vars', type=Path, help=tr('Original external Console variable file for a native bundle'))
        options.add_argument('--terraform-vars', type=Path, help=tr('Original reviewed external Terraform variable file for native lifecycle operations'))
        options.add_argument('--terraform-input', type=Path, help=tr('Read explicit ordinary JSON inputs for --terraform-handoff instead of prompting'))
        options.add_argument('--preview', action='store_true', help=tr('Show the uninstall targets without deleting resources'))
        options.add_argument('--cleanup-timeout', type=int, default=900, help=argparse.SUPPRESS)
        options.add_argument('--legacy-console-launch', type=Path, help=argparse.SUPPRESS)
        options.add_argument('--cluster-only', action='store_true', help=tr('Delete only the Kafka cluster and keep Console'))
        options.add_argument('--include-created-resources', action='store_true',
                             help=tr('Remove eligible dedicated resources during full uninstall (enabled by default)'))
        options.add_argument('--console-url', help=tr('Use another address for the same Console when opening or uninstalling'))
        options.add_argument('--repair-eks-access', action='store_true',
                             help=tr('Allow this computer’s public IPv4 address on the saved EKS cluster if needed to open Console'))
        options.add_argument('--execute-reviewed-deployment', action='store_true', help=argparse.SUPPRESS)
        options.add_argument('--receipt', type=Path, help=tr('Choose a signed request folder when multiple cluster receipts match'))
        options.add_argument('--instance-configs', type=Path,
                            help=tr('Optional JSON file mapping instance config keys to strings'))
        args = parser.parse_args(argv)
        if args.with_verification and not args.deploy_from:
            parser.error(tr('--with-verification requires --deploy-from.'))
        if args.check_ready_from:
            from native_terraform_delivery import dispatch
            from huh_ui import HuhForms
            if any(value for key, value in vars(args).items()
                   if key not in {'check_ready_from', 'lang', 'ui', 'cleanup_timeout'}):
                parser.error(tr('Run the Kafka readiness check separately.'))
            return dispatch(UI(forms=HuhForms.for_terminal(args.ui)), args.check_ready_from, 'readiness', args)
        if args.check_console_ssh:
            from native_console_ssh import check
            from huh_ui import HuhForms
            if any(value for key, value in vars(args).items()
                   if key not in {'check_console_ssh', 'lang', 'ui', 'cleanup_timeout'}):
                parser.error(tr('Run the Console SSH check separately from deployment and verification.'))
            return check(UI(forms=HuhForms.for_terminal(args.ui)), args.check_console_ssh)
        if args.verify_from:
            from verification_flow import independent
            from huh_ui import HuhForms
            action = args.verification_action or 'run'
            if (action != 'run' and args.verification_client) or (action == 'run') != (args.run_id is None) or any(
                    value for key, value in vars(args).items()
                    if key not in {'verify_from', 'lang', 'ui', 'run_id', 'verification_action', 'verification_client', 'cleanup_timeout'}):
                parser.error(tr('Use --run-id only for verification status, retry or cleanup. Do not combine verification with deployment options.'))
            return independent(UI(forms=HuhForms.for_terminal(args.ui)), args.verify_from, action, args.run_id, client=args.verification_client)
        if args.run_id or args.verification_action or args.verification_client:
            parser.error(tr('Verification options require --verify-from.'))
        if not args.cleanup_from and (args.cluster_only or args.receipt or args.include_created_resources):
            parser.error(tr('Uninstall options require --cleanup-from.'))
        if args.preview and not (args.cleanup_from or args.deploy_from or args.terraform_native_deploy or args.terraform_native_uninstall or args.terraform_native_resume):
            parser.error(tr('--preview requires an uninstall or native lifecycle plan.'))
        if args.cluster_only and args.include_created_resources:
            parser.error(tr('--include-created-resources requires a full uninstall. Omit --cluster-only.'))
        if args.console_url and not (args.cleanup_from or args.open_console_from):
            parser.error(tr('--console-url requires --open-console-from or --cleanup-from.'))
        if args.repair_eks_access and (not args.open_console_from or args.console_url):
            parser.error(tr('--repair-eks-access requires --open-console-from with the saved EKS connection.'))
        if args.execute_reviewed_deployment and args.deploy_from is None:
            parser.error(tr('Terraform execution requires the reviewed deployment folder.'))
        if args.terraform_input and args.terraform_input.parent.name == 'terraform-ordinary-handoff':
            original = args.terraform_input.parent.parent
            if os.path.lexists(original / 'terraform' / '.wizard-delivery'):
                print(tr('This review already belongs to a deployment. Keep its original folder and use --deploy-from.'))
                return 1
        if args.terraform_input and not (args.terraform_handoff or args.terraform_native_package or args.terraform_native_console_package or args.terraform_native_bundle):
            parser.error(tr('--terraform-input requires --terraform-handoff or --terraform-native-package.'))
        lifecycle_modes = ((args.terraform_native_deploy, 'deploy'), (args.terraform_native_resume, 'resume'),
                           (args.terraform_native_uninstall, 'uninstall'), (args.terraform_native_status, 'status'))
        selected = next(((directory, operation) for directory, operation in lifecycle_modes if directory), None)
        if (args.terraform_vars or args.terraform_console_vars or args.terraform_console_ssh_key) and not (args.deploy_from or args.cleanup_from) and (selected is None or selected[1] == 'status'):
            parser.error(tr('--terraform-vars requires a native install, resume or uninstall operation.'))
        if selected:
            directory, operation = selected
            if args.instance_configs or args.legacy_console_launch:
                parser.error(tr('Native lifecycle operations cannot be combined with legacy execution or instance configuration options.'))
            from huh_ui import HuhForms
            from native_terraform_lifecycle import lifecycle
            from native_terraform_bundle import MARKER, bundle_lifecycle
            ui = UI(forms=HuhForms.for_terminal(args.ui))
            from native_terraform_delivery import CONTRACT, dispatch
            if (os.path.lexists(directory / CONTRACT) or os.path.lexists(directory / '.wizard-delivery')) and operation != 'status':
                if directory.name != 'terraform':
                    parser.error(tr('Use the original deployment folder.'))
                return dispatch(ui, directory.parent, operation, args)
            if os.path.lexists(directory / MARKER):
                return bundle_lifecycle(ui, directory, operation, args.terraform_vars,
                                        console_variables=args.terraform_console_vars, preview=args.preview,
                                        console_ssh_key=args.terraform_console_ssh_key)
            if args.terraform_console_vars or args.terraform_console_ssh_key:
                parser.error(tr('--terraform-console-vars requires a native deployment bundle.'))
            return lifecycle(ui, directory, operation, args.terraform_vars, preview=args.preview)
        if args.terraform_native_check:
            if args.instance_configs or args.legacy_console_launch:
                parser.error(tr('Terraform handoff accepts only ordinary input fields.'))
            from native_terraform_check import run_check
            from native_terraform_bundle import MARKER, check_bundle
            if os.path.lexists(args.terraform_native_check / MARKER):
                return check_bundle(args.terraform_native_check)
            return run_check(args.terraform_native_check)
        if args.terraform_native_bundle:
            if not args.terraform_input or args.instance_configs or args.legacy_console_launch:
                parser.error(tr('Native Terraform package export requires --terraform-input with an ordinary handoff manifest.'))
            from native_terraform_bundle import export_bundle
            return export_bundle(args)
        if args.terraform_native_console_package:
            if not args.terraform_input or args.instance_configs or args.legacy_console_launch:
                parser.error(tr('Native Terraform package export requires --terraform-input with an ordinary handoff manifest.'))
            from native_terraform_handoff import run_native_console_package
            return run_native_console_package(args)
        if args.terraform_native_package:
            if not args.terraform_input or args.instance_configs or args.legacy_console_launch:
                parser.error(tr('Native Terraform package export requires --terraform-input with an ordinary handoff manifest.'))
            from native_terraform_handoff import run_native_package
            return run_native_package(args)
        if args.terraform_handoff:
            if args.instance_configs or args.legacy_console_launch:
                parser.error(tr('Terraform handoff accepts only ordinary input fields.'))
            from huh_ui import HuhForms
            from native_terraform_handoff import run_handoff
            return run_handoff(args, UI(forms=HuhForms.for_terminal(args.ui)), Back)
        return run_setup(args)


def run_setup(args):
    with diagnostics.diagnostic_session() as report:
        status = run_setup_workflow(args, report)
        return report.finish(status)


def run_setup_workflow(args, report):
    try:
        from configuration_checkpoint import deployment_started, exists as has_checkpoint
        from deployment_operation import NATIVE_CLAIM
        from native_terraform_foundation import present as native_preparation_present
        from deployment_layout import records_directory
        from flows import AWSWizard
        from huh_ui import HuhForms
        from model import load_instance_configs
        from software_deployment import PLAN as SOFTWARE_PLAN
        configs = load_instance_configs(args.instance_configs) if args.instance_configs else {}
        ui = UI(forms=HuhForms.for_terminal(args.ui))
        if args.open_console_from:
            if getattr(args, 'repair_eks_access', False):
                raise SetupError(tr('Access repair cannot be applied from this wizard. Review the original installation and ask the EKS owner to check access.'))
            report.start(bundle_root(records_directory(args.open_console_from)).resolve(), 'open_console')
            from console_access import open_console
            return open_console(ui, args.open_console_from, args.console_url,
                                repair_eks_access=getattr(args, 'repair_eks_access', False))
        from native_terraform_delivery import dispatch, is_delivery
        source = args.cleanup_from or args.deploy_from
        if source and is_delivery(source):
            report.start(bundle_root(records_directory(source)).resolve(),
                         'uninstall' if args.cleanup_from else 'continue_console_deployment')
            return dispatch(ui, source, 'uninstall' if args.cleanup_from else 'deploy', args)
        if args.with_verification:
            raise SetupError(tr('Use a saved native deployment for client checks.'))
        if args.deploy_from and args.preview:
            raise SetupError(tr('A preview requires the original native Terraform bundle. No operation was submitted.'))
        if args.cleanup_from:
            directory = records_directory(args.cleanup_from)
            if not args.preview:
                report.start(bundle_root(directory).resolve(), 'uninstall')
                raise SetupError(tr('This folder has no verified native deployment. Use the original installer to remove its resources. Nothing was deleted.'))
            if os.path.lexists(directory / NATIVE_CLAIM) or native_preparation_present(directory):
                raise SetupError(tr('This review belongs to a native Terraform bundle. Use the native bundle lifecycle instead.'))
            report.start(bundle_root(directory).resolve(), 'uninstall_preview' if args.preview else 'uninstall')
            if (directory / SOFTWARE_PLAN).is_file():
                from software_deployment import uninstall_software
                return uninstall_software(ui, directory, preview=args.preview)
            from deployment_cleanup import uninstall_deployment
            return uninstall_deployment(ui, args.cleanup_from, preview=args.preview,
                                        cluster_only=args.cluster_only, console_url=args.console_url, receipt=args.receipt,
                                        include_created_resources=args.include_created_resources,
                                        timeout=getattr(args, 'cleanup_timeout', 900),
                                        console_launch=getattr(args, 'legacy_console_launch', None))
        directory = records_directory(args.deploy_from or args.output)
        if os.path.lexists(directory / NATIVE_CLAIM):
            raise SetupError(tr('This review belongs to a native Terraform bundle. Use the native bundle lifecycle instead.'))
        resume = has_checkpoint(directory)
        if (args.deploy_from and not getattr(args, 'execute_reviewed_deployment', False) and not resume
                and directory != bundle_root(directory) and (
                    (directory / SOFTWARE_PLAN).is_file() or (
                        (directory / 'review.json').is_file()
                        and (bundle_root(directory) / 'terraform' / 'deploy.sh').is_file()))):
            from final_deployment import finish_deployment
            finish_deployment(ui, directory, inspect_only=True)
            return 0
        if getattr(args, 'execute_reviewed_deployment', False) or (directory / SOFTWARE_PLAN).is_file() or (
                resume and deployment_started(directory)) or (args.deploy_from and not resume):
            report.start(bundle_root(directory).resolve(), 'continue_console_deployment')
            raise SetupError(tr('No native deployment or unfinished configuration was found. Earlier wizard versions used separate deployment records. Keep the original directory and use the original installer. Nothing was submitted.'))
        if not resume:
            pause = sys.stdin.isatty() and sys.stdout.isatty()
            # Restore the shell's screen on Enter, EOF or interrupt without clearing its history.
            with ui.show.console.screen(hide_cursor=False) if pause and ui.show.interactive else nullcontext():
                ui.show.introduction()
                if pause:
                    prompt = tr('Press Enter to start setup')
                    if ui.read is _read_visible_line and ui.show.interactive:
                        ui.show.start_prompt(prompt)
                        ui.read('')
                    else:
                        ui.read(prompt + ' ')
        try:
            wizard = AWSWizard(directory, ui=ui, resume=resume, organized=not resume)
        except FileExistsError:
            raise SetupError(tr('The requested output path already exists. Use --output with a new path for a fresh run, or use --deploy-from with the original folder to continue a prepared deployment.')) from None
        except PermissionError:
            raise SetupError(tr('The wizard could not create the output folder. Choose a new --output path under a directory where your terminal user can create files.')) from None
        report.start(bundle_root(wizard.directory), 'resume_configuration' if resume else 'configure')
        wizard.state['instance_configs'] = configs
        from native_terraform_delivery import deliver
        wizard.delivery = deliver
        ui.native_delivery = True
        wizard.enable_configuration_modes()
        wizard.run(persist=True, resume=resume, supplied_configs=configs if args.instance_configs else None)
        return getattr(wizard, 'software_exit', 0)
    except (EOFError, KeyboardInterrupt):
        print(tr('\nSetup stopped.'), file=sys.stderr)
        return 130
    except (SetupError, OSError) as e:
        diagnostics.record_error(e)
        print(str(e), file=sys.stderr)
        return 1
    return 0

if __name__ == '__main__':
    sys.exit(main())
