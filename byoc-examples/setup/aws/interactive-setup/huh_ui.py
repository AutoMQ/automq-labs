"""Connect Python's setup flow to the Huh forms rendered in the user's terminal."""

from functools import cache
import json
import os
from pathlib import Path
import subprocess
import sys

from core import Back, SetupError
from i18n import tr


HELPER = Path(__file__).resolve().parent / 'huh-ui' / 'automq-setup-huh'


class HuhForms:
    @staticmethod
    @cache
    def supports_error_card():
        try:
            result = subprocess.run([str(HELPER), '--supports-inline-error-card'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    @classmethod
    def for_terminal(cls, mode):
        if mode == 'plain':
            return None
        interactive = (os.name == 'posix' and sys.stdin.isatty() and sys.stdout.isatty()
                       and os.environ.get('TERM') != 'dumb')
        if interactive and HELPER.is_file() and os.access(HELPER, os.X_OK):
            return cls()
        if mode == 'huh':
            if not interactive:
                raise SetupError(tr('Huh requires an interactive terminal. Use --ui plain for numbered prompts.'))
            raise SetupError(tr('Build the Huh executable in the wizard’s huh-ui directory, or use --ui plain.'))
        return None

    def _run(self, kind, title, keys, actions=(), *, note='', **fields):
        notice = getattr(self, 'error_notice', None)
        self.error_notice = None
        views = getattr(self, 'step_views', {})
        action_keys = []
        for line in actions:
            key, _, label = line.partition('. ')
            if len(key) == 1:
                action_keys.append((key, label))
        shortcuts = []
        if 'summary' in views:
            shortcuts.append(('F2', tr('View summary')))
        if 'options' in views:
            shortcuts.append(('F3', tr('Option details')))
        if 'docs' in views:
            shortcuts.append(('Ctrl+L', tr('Official docs')))
        menu_values = {option['value'] for option in fields.get('options', ())}
        shortcut_actions = [(key, label) for key, label in action_keys
                            if key not in menu_values and (key, label) != ('b', tr('Back'))]
        key_help = [f'[{key}] {label}' for key, label in (*keys, *shortcut_actions, *shortcuts)]
        # An older helper reads description. A current helper renders note and
        # keyHelp in separate regions.
        description = '\n'.join(part for part in (note, ' · '.join(key_help)) if part)
        request = dict(kind=kind, title=title, description=description, note=note, errorCard=notice,
                       keyHelp=key_help, keyHelpTitle=tr('Keyboard shortcuts'),
                       stepKeyCount=len(shortcuts),
                       actions=[key for key, _ in action_keys], views=views,
                       viewHint=tr('↑/↓ Scroll · Esc return to the step'), **fields)
        guide = getattr(self, 'option_guide', None)
        if guide and 'options' in views:
            request['optionGuide'] = dict(
                title=guide.title, intro=guide.intro, entries=guide.entries,
                whenLabel=tr('When to choose it'), effectLabel=tr('What happens next'),
                keysHint=tr('↑/↓ Browse options · Esc return to menu'),
                pageHint=tr('PgUp/PgDn scroll'),
            )
        # Keep the protocol pipes separate from keyboard input and terminal output.
        with os.fdopen(os.dup(sys.stdin.fileno()), 'rb') as terminal_input, \
             os.fdopen(os.dup(sys.stdout.fileno()), 'wb') as terminal_output:
            channels = (terminal_input.fileno(), terminal_output.fileno())
            process = subprocess.run(
                [str(HELPER), *map(str, channels)], input=json.dumps(request),
                stdout=subprocess.PIPE, text=True, encoding='utf-8', pass_fds=channels,
            )
        if process.returncode in (130, -2):
            raise KeyboardInterrupt
        if process.returncode:
            raise OSError(tr('Huh could not display this form. Restart with --ui plain.'))
        try:
            result = json.loads(process.stdout)
        except (ValueError, TypeError):
            raise OSError(tr('Huh did not return a form response. Restart with --ui plain.')) from None
        if result['action'] in ('esc', 'b'):
            raise Back()
        return result

    @staticmethod
    def _options(options):
        return [{'label': label, 'value': value} for value, label in options]

    def select(self, title, options, current='', actions=(), *, no_match=None):
        keys = (('↑/↓', tr('Move')), ('Enter', tr('Select')), ('/', tr('Search')), ('Esc', tr('Back')))
        search_help = tr('No matches. Edit the search or press Esc to return to the list.')
        if no_match:
            search_help = no_match + ' ' + tr('Press Esc to clear the search and return to the list.')
        # A distinct field kind also prevents older helpers from silently
        # accepting the first row in a menu that needs explicit navigation.
        kind = 'select-unfocused' if current is None else 'select'
        result = self._run(kind, title, keys, actions, noMatches=search_help,
                           options=self._options(options), value=current or '')
        return result['action'] or result['value']

    def multi(self, title, options, selected, count, actions):
        if count:
            validation = tr('Select exactly {0} options.', count)
        else:
            validation = tr('Select at least one option.')
        keys = (('↑/↓', tr('Move')), ('Space', tr('Toggle selection')), ('Enter', tr('Confirm')),
                ('/', tr('Search')), ('Esc', tr('Back')))
        result = self._run('multi', title, keys, actions,
                           noMatches=tr('No matches. Edit the search or press Esc to return to the list.'),
                           options=self._options(options), values=selected, count=count or 0,
                           validation=validation)
        return result['action'] or ','.join(result['values'])

    def input(self, title, placeholder='', secret=False, *, initial=''):
        submit = tr('Submit with default if blank') if placeholder else tr('Submit')
        keys = (('Enter', submit), ('Esc', tr('Back')))
        if secret:
            result = self._run('password', title, keys, note=tr('Input is hidden.'),
                               receipt=tr('Paste received. Press Enter to submit.'),
                               validation=tr('Paste a single-line value without control characters.'))
        else:
            result = self._run('input', title, keys, placeholder=placeholder, value=initial)
        return result['value']

    def confirm(self, title, *, note='', affirmative=None, negative=None):
        keys = (('←/→', tr('Move')), ('Enter', tr('Submit')), ('Esc', tr('Back')))
        result = self._run('confirm', title, keys, note=note, confirmDialog=bool(note),
                           affirmative=affirmative or tr('Confirm and continue'), negative=negative or tr('Back'))
        return result['confirmed']
