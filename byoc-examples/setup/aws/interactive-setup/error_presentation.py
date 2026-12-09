"""Shared, renderer-independent error notice for the wizard UI.

The caller supplies user-facing text and an already allowlisted diagnostic code.
Raw technical details are deliberately not part of this interface.
"""

from dataclasses import dataclass
from typing import Optional, Tuple

from i18n import tr


@dataclass(frozen=True)
class ErrorPresentation:
    title: str
    reason: str
    diagnostic: Optional[str]
    impact: str
    actions: Tuple[str, ...]

    @classmethod
    def create(cls, title, *, reason, impact, recovery, code=None):
        actions = tuple(dict.fromkeys(action for action in recovery if action.strip()))
        if not actions:
            actions = (tr('No specific recovery instructions are available.'),)
        return cls(title, reason if reason.strip() else tr('The cause is unknown.'),
                   tr('Diagnostic code: {0}', code) if code else None,
                   impact, actions)

    def card(self):
        reasons = self.reason.splitlines()
        reason_detail = '\n'.join((*reasons[1:], *((self.diagnostic,) if self.diagnostic else ())))
        recovery_detail = '\n'.join(self.actions[1:])
        summary = '\n'.join((*((self.impact,) if self.impact else ()), *self.actions[:1]))
        return {
            'title': self.title,
            'sections': [
                {'heading': '• ' + tr('What caused it'), 'summary': reasons[0],
                 'detail': reason_detail, 'plainDetail': reason_detail},
                {'heading': '→ ' + tr('How to continue'), 'summary': summary,
                 'detail': recovery_detail, 'plainDetail': recovery_detail},
            ],
            'expandLabel': tr('▸ Expand'), 'collapseLabel': tr('▾ Collapse'),
            'focusHint': tr('Tab  Focus error details'),
            'keysHint': tr('Tab  Switch section · Enter  Expand or collapse · Esc  Return'),
            'pageHint': tr('↑/↓ Scroll · PgUp/PgDn Page'),
            'pageLabel': tr('Page {0} of {1}', '{page}', '{pages}'),
        }

    def show_plain(self, ui):
        ui.notice_heading(self.title, 'error')
        ui.notice_heading(tr('What caused it'), 'reason')
        ui.explain(self.reason)
        if self.diagnostic:
            ui.explain(self.diagnostic)
        ui.notice_heading(tr('How to continue'), 'recovery')
        if self.impact:
            ui.explain(self.impact)
        for action in self.actions:
            ui.explain(action)
        ui.show('')
