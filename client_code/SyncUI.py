import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
"""Formatting and friendly RPC handling shared by the finance sync Forms."""
from datetime import datetime, timezone
from anvil import Notification
import anvil.server

# The current API documents PermissionDenied, while the client stub omits it.
PermissionDenied = getattr(anvil.server, "PermissionDenied")
ConnectionErrors = (
    getattr(anvil.server, 'TimeoutError'),
    getattr(anvil.server, 'RuntimeUnavailableError'),
    getattr(anvil.server, 'SessionExpiredError'),
    getattr(anvil.server, 'UplinkDisconnectedError'),
)


def utc(value):
    return value.strftime('%Y-%m-%d %H:%M:%S UTC') if value else 'Unavailable'


def elapsed(start, end=None):
    if not start:
        return 'Not started'
    now = end or datetime.now(timezone.utc)
    seconds = max(0, int((now - start).total_seconds()))
    return '{}m {}s'.format(seconds // 60, seconds % 60)


def size(value):
    return '{:,.2f} MiB'.format(float(value or 0) / 1048576)


def call(name, *args, **kwargs):
    try:
        with anvil.server.no_loading_indicator:
            return anvil.server.call(name, *args, **kwargs)
    except PermissionDenied:
        Notification("You don't have access to this finance operation. Sign in with an authorized account.").show()
    except anvil.server.AppOfflineError:
        Notification('The app is offline. Reconnect and try again.').show()
    except ConnectionErrors:
        Notification('The connection or session is unavailable. Sign in again or retry shortly.').show()
    except anvil.server.AnvilWrappedError as error:
        detail = str(error)[:300] if name.startswith('fin_') else ''
        Notification('The operation could not be completed. Try again or contact your administrator.' + (' Details: ' + detail if detail else ''), timeout=15).show()
    return None
