"""Shared presentation for local deployment-file handoff."""

from pathlib import Path
from stat import S_ISREG

from i18n import tr


def show_deployment_handoff(ui, *, guide, guidance, resume, paused=False):
    """Present only local file status and existing instructions; do not execute."""
    ui.section(tr('Manual deployment handoff'))
    if paused:
        ui.explain(tr('Deployment paused. Check the saved state before continuing.'))
    ui.explain(tr('Deployment and verification are not confirmed by this handoff.'))
    guide = Path(guide)
    try:
        info = guide.stat()
        if not S_ISREG(info.st_mode):
            ui.show(tr('Deployment file guide is not a regular file: {0}', guide))
        elif info.st_size == 0:
            ui.show(tr('Deployment file guide is empty: {0}', guide))
        else:
            ui.show(tr('Deployment file guide: {0}', guide))
            ui.explain(guidance)
    except (FileNotFoundError, NotADirectoryError):
        ui.show(tr('Deployment file guide was not found: {0}', guide))
    except OSError:
        ui.show(tr('Could not check the deployment file guide: {0}', guide))
    ui.explain(tr('Resume this deployment from its saved choices with the following command.'))
    ui.show(resume)
