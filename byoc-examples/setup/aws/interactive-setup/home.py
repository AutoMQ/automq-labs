"""Read the environment's billing prerequisites from the trusted Home endpoint."""
import base64
from http.client import HTTPException
import json
import re
import urllib.error
import urllib.request
from i18n import tr
from core import SetupError

HOME_ORIGIN = 'https://console.automq.cloud'

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward environment credentials to another endpoint.
        return None


def subscription_status(body):
    if body is None or body == {}:
        raise SetupError(tr('AutoMQ Cloud reports no subscription or trial for this environment. Ask the environment owner to activate one in AutoMQ Cloud. When it becomes available, keep the current installation command to check again.'))
    if not isinstance(body, dict):
        raise SetupError(tr('AutoMQ Cloud did not return a readable subscription record. The wizard cannot check billing for this environment. Verify its subscription in AutoMQ Cloud, then keep the current installation command to check again.'))
    payment = body.get('activePayment') or {}
    if body.get('state') == 'Trial' or (isinstance(payment, dict) and payment.get('state') == 'Valid'):
        return {'available': True, 'subscriptionState': body.get('state'), 'activePaymentState': payment.get('state') if isinstance(payment, dict) else None}
    raise SetupError(tr('AutoMQ Cloud did not report an available trial or valid payment method for this environment. Ask the environment owner to check both in AutoMQ Cloud. When either is available, keep the current installation command to check again.'))


def read_subscription(home):
    auth = base64.b64encode((home['clientId'] + ':' + home['clientSecret']).encode()).decode()
    request = urllib.request.Request(HOME_ORIGIN + '/agentapi/v1/environments/postpaid-subscriptions', headers={'Authorization': 'Basic ' + auth})
    try:
        opener = urllib.request.build_opener(NoRedirect())
        with opener.open(request, timeout=30) as response:
            raw = response.read(1024 * 1024).decode()
        body = json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise SetupError(tr('AutoMQ Cloud rejected the subscription check (HTTP {0}). Open the intended environment in AutoMQ Cloud, copy its current installation command, then choose Replace installation command in the wizard.', error.code)) from None
        raise SetupError(tr('The subscription check stopped before the wizard could read the available subscription (HTTP {0}). Open the intended environment in AutoMQ Cloud and verify its subscription. When it is visible there, keep the current installation command to check again.', error.code)) from None
    except (OSError, HTTPException):
        raise SetupError(tr('This computer could not complete the subscription request to AutoMQ Cloud. From this computer, check that you can reach {0}. When it is reachable, keep the current installation command to check again.', HOME_ORIGIN)) from None
    except ValueError:
        raise SetupError(tr('AutoMQ Cloud did not return a readable subscription record. The wizard cannot check billing for this environment. Verify its subscription in AutoMQ Cloud, then keep the current installation command to check again.')) from None
    return subscription_status(body)


def prepare_public_dns(home):
    """Prepare the environment DNS role without requesting a server certificate."""
    auth = base64.b64encode((home['clientId'] + ':' + home['clientSecret']).encode()).decode()
    request = urllib.request.Request(HOME_ORIGIN + '/agentapi/v1/environments/public-dns-zones',
        data=json.dumps({'enableTls': False}).encode(), method='POST',
        headers={'Authorization': 'Basic ' + auth, 'Content-Type': 'application/json'})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
            body = json.loads(response.read(1024 * 1024))
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise SetupError(tr('AutoMQ Cloud rejected the public DNS request for this environment (HTTP {0}). Return to the installation command step and replace the command with the current one for this environment before preparing public DNS again.', error.code)) from None
        raise SetupError(tr('AutoMQ Cloud did not confirm public DNS preparation (HTTP {0}). The DNS zone or role may already exist. Ask the environment owner to verify the DNS setup for this environment, then prepare public DNS again from the same environment.', error.code)) from None
    except (OSError, HTTPException):
        raise SetupError(tr('This computer could not complete the public DNS request to AutoMQ Cloud. The DNS zone or role may already exist. Check that this computer can reach {0}, then use the same environment to prepare public DNS again.', HOME_ORIGIN)) from None
    except ValueError:
        raise SetupError(tr('AutoMQ Cloud did not return the hosted zone ID and DNS role needed to continue. Ask the environment owner to verify the public DNS setup for this environment, then prepare public DNS again from the same environment.')) from None
    zone = body.get('hostedZoneId') if isinstance(body, dict) else None
    role = body.get('crossAccountRole') if isinstance(body, dict) else None
    if (not isinstance(zone, str) or not re.fullmatch(r'(?:/hostedzone/)?Z[A-Z0-9]+', zone)
            or not isinstance(role, str) or not re.fullmatch(r'arn:aws:iam::\d{12}:role/[\w+=,.@/-]+', role)):
        raise SetupError(tr('AutoMQ Cloud did not return the hosted zone ID and DNS role needed to continue. Ask the environment owner to verify the public DNS setup for this environment, then prepare public DNS again from the same environment.'))
    return {'hostedZoneId': zone.split('/')[-1], 'crossAccountRole': role}
