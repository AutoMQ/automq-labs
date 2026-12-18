"""Operation feedback delegated to Rich, with plain-text log support."""
from contextlib import contextmanager
from threading import Event, Thread
from time import monotonic
from i18n import tr
from wizard_diagnostics import check


@contextmanager
def operation(show, label, interval=10, *, stage=None, service=None, action=None):
    with check(stage, service=service, action=action):
        if stage == 'aws.read' and hasattr(type(show), 'discovery'):
            with show.discovery(label):
                yield
            return
        if hasattr(show, "operation"):
            with show.operation(label, interval):
                yield
            return
        started = monotonic()
        stopped = Event()
        show(tr('{0}...', label))
        heartbeat_message = tr('Still working: {0} ({1:.0f}s)')

        def heartbeat():
            while not stopped.wait(interval):
                show(heartbeat_message.format(label, monotonic() - started))

        worker = Thread(target=heartbeat, daemon=True)
        worker.start()
        outcome = 'Done'
        try:
            yield
        except BaseException:
            outcome = 'Stopped'
            raise
        finally:
            stopped.set()
            worker.join()
            show(tr('{0}: {1} ({2:.1f}s)', tr(outcome), label, monotonic() - started))


class ReportingAWS:
    """Report every read, including checks which do not use a resource list."""
    def __init__(self, client, show):
        self.client, self.show = client, show
        self.region = client.region

    def read(self, service, action, *args, timeout=None):
        # Never display arguments, response bodies or credentials in status lines.
        verb = tr('Searching') if action.startswith(('list-', 'describe-')) else tr('Checking')
        label = tr('{0}: {1} / {2}', verb, service, action)
        from core import AWS

        operation_name = action if action in AWS.ALLOWED.get(service, ()) else None
        with operation(self.show, label, stage='aws.read',
                       service=service if operation_name else None, action=operation_name):
            kwargs = {} if timeout is None else {'timeout': timeout}
            return self.client.read(service, action, *args, **kwargs)

    def create_hosted_zone(self, state):
        with operation(self.show, tr('Creating the Route 53 private hosted zone'), stage='route53.create_private_zone'):
            return self.client.create_hosted_zone(state)

    def tag_hosted_zone(self, name, zone_id):
        with operation(self.show, tr('Tagging the Route 53 private hosted zone'), stage='route53.tag_private_zone'):
            self.client.tag_hosted_zone(name, zone_id)
