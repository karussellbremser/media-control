"""The site log: one line per event -- logins and logouts, page loads, the filter settings used, the titles opened -- appended to
the file config.ini's [server] log_path names. Without that key nothing is logged. A line reads
"<date> <time>  <user>  <client address>  <event>  <text>"; the user is "-" when the web UI has no login."""
import datetime
import sys
import zoneinfo

from flask import request

import serverconfig

MAX_TEXT = 500  # characters of a line's text: what a visitor types must not be able to grow the file at will

try:
    _ZONE = zoneinfo.ZoneInfo(serverconfig.SERVER_LOG_TIMEZONE) if serverconfig.SERVER_LOG_TIMEZONE else None
except (zoneinfo.ZoneInfoNotFoundError, ValueError):
    sys.exit("config.ini: [server] log_timezone '" + serverconfig.SERVER_LOG_TIMEZONE + "' is not a known time zone "
             "(on Windows, time zone names need the tzdata package: pip install tzdata)")


def enabled():
    return serverconfig.SERVER_LOG_PATH is not None


def clean(text, limit=MAX_TEXT):
    """text on one line and not overlong: line breaks and other control characters would let a visitor forge lines."""
    text = "".join(c if c.isprintable() else " " for c in str(text))
    return text if len(text) <= limit else text[:limit - 3] + "..."


def write(user, event, text=""):
    """Appends one line for the request being handled (its client address goes with it). A log that can't be written is
    reported on stderr and never fails the request."""
    if not enabled():
        return
    line = "%s  %-12s  %-15s  %-6s  %s" % (datetime.datetime.now(_ZONE).strftime("%Y-%m-%d %H:%M:%S"), clean(user or "-", 60),
                                           clean(request.remote_addr or "-", 45), event, clean(text))
    try:
        # opened per line and written in one go: gunicorn's two processes append to the same file
        with open(serverconfig.SERVER_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line.rstrip() + "\n")
    except OSError as e:
        print("warning: can't write the site log: " + str(e), file=sys.stderr)
