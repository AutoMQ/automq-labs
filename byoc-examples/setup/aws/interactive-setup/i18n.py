"""Message catalogs for the interactive setup command."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import json
from pathlib import Path


LANGUAGES = ('en', 'zh-CN')
_language = ContextVar('setup_language', default='en')


@contextmanager
def use_language(language):
    token = _language.set(language)
    try:
        yield
    finally:
        _language.reset(token)


@lru_cache(maxsize=None)
def catalog(language):
    if language == 'en':
        return {}
    path = Path(__file__).resolve().parent / 'locales' / f'{language}.json'
    return json.loads(path.read_text(encoding='utf-8'))


def current_language():
    return _language.get()


def tr(message, *values):
    template = catalog(_language.get()).get(message, message)
    return template.format(*values) if values else template


def setup_language_guidance():
    return tr('Choose the interface language with --lang before starting. '
              'You cannot switch languages while the wizard is running. '
              'To use another language, start a new setup in a new output folder.')
