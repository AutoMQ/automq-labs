"""Shared presentation for an existing, saved deployment-file handoff."""

from i18n import tr


def show_deployment_handoff(ui, *, guide, guidance, resume):
    """Present caller-provided files and instructions without executing anything."""
    ui.section(tr('Manual deployment handoff'))
    ui.explain(tr('Deployment and verification are not confirmed by this handoff.'))
    ui.show(tr('Deployment file guide: {0}', guide))
    ui.explain(guidance)
    ui.explain(tr('Resume this deployment from its saved choices with the following command.'))
    ui.show(resume)
