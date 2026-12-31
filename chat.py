"""
Google Chat notifications through incoming webhooks (one Chat space per school).

Hall Pass only posts to the webhook URLs an admin pastes in (Setup → Notifications). Sending
happens on one background thread, so a slow or unreachable Google never holds up a kiosk. Google
allows about one message per second per space, so messages to the same webhook are spaced out;
429 and 5xx answers are retried a few times, then dropped (and logged).
"""
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import eventlog

# CHAT_WEBHOOK_BASE is only for testing against a fake server.
WEBHOOK_BASE = os.environ.get("CHAT_WEBHOOK_BASE", "https://chat.googleapis.com").rstrip("/")
WEBHOOK_RE = re.compile("^" + re.escape(WEBHOOK_BASE) + r"/v1/spaces/([A-Za-z0-9_-]+)/messages\?\S+$")
MIN_GAP = 1.1          # seconds between posts to one webhook
RETRIES = 3
TIMEOUT = 10

_q = queue.Queue(maxsize=2000)
_state = {"thread": None, "last_post": {}, "last_error_report": 0.0}
_lock = threading.Lock()


def valid_webhook(url):
    return bool(WEBHOOK_RE.match(url or ""))


def space_of(url):
    """The space id in a webhook URL (safe to show; the key and token are not)."""
    m = WEBHOOK_RE.match(url or "")
    return m.group(1) if m else ""


def _post(url, text, thread_key=None):
    """Send one message now. Returns (ok, error text, retryable)."""
    body = {"text": text}
    if thread_key:
        body["thread"] = {"threadKey": thread_key}
        url += "&" + urllib.parse.urlencode({"messageReplyOption": "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json; charset=UTF-8"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            r.read()
        return True, "", False
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode() or "{}").get("error", {}).get("message", "")
        except (ValueError, OSError, AttributeError):
            pass
        return False, f"HTTP {e.code}" + (f": {detail}" if detail else ""), e.code == 429 or e.code >= 500
    except (urllib.error.URLError, OSError) as e:
        return False, str(getattr(e, "reason", e)), True


def send_now(url, text, thread_key=None):
    """Send right away (for the admin page's test button). Returns (ok, error text)."""
    ok, err, _ = _post(url, text, thread_key)
    return ok, err


def _wait_turn(url):
    gap = MIN_GAP - (time.monotonic() - _state["last_post"].get(url, 0))
    if gap > 0:
        time.sleep(gap)
    _state["last_post"][url] = time.monotonic()


def _worker():
    while True:
        url, text, thread_key, meta = _q.get()
        try:
            err = ""
            for attempt in range(RETRIES):
                _wait_turn(url)
                ok, err, retry = _post(url, text, thread_key)
                if ok or not retry:
                    break
                time.sleep(2 ** attempt * 2)
            else:
                ok = False
            if not ok:
                eventlog.event("chat_failed", "Google Chat notification not delivered", logging.WARNING,
                               space=space_of(url), error=err[:200], **meta)
        except Exception as e:   # noqa: BLE001 - keep the sender alive
            print(f"Chat sender error: {e}", file=sys.stderr, flush=True)
        finally:
            _q.task_done()


def send(url, text, thread_key=None, **meta):
    """Queue a message (never blocks). meta = fields for the log if it can't be delivered."""
    with _lock:
        if _state["thread"] is None:
            _state["thread"] = threading.Thread(target=_worker, name="chat-sender", daemon=True)
            _state["thread"].start()
    try:
        _q.put_nowait((url, text, thread_key, meta))
    except queue.Full:
        if time.monotonic() - _state["last_error_report"] > 60:
            _state["last_error_report"] = time.monotonic()
            print("Chat notifications: queue full, dropping messages", file=sys.stderr, flush=True)


def flush(timeout=30):
    """Wait (up to timeout seconds) until everything queued has been sent. For tests."""
    end = time.monotonic() + timeout
    while _q.unfinished_tasks and time.monotonic() < end:
        time.sleep(0.05)
