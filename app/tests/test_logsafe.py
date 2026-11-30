"""The log never shows the Telegram bot's token."""

import io
import logging

from plainboard import logsafe

TOKEN = "123456:AAExampleTokenValue-xyz"


def test_the_bots_token_is_masked_in_request_lines_and_tracebacks():
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setFormatter(logsafe.MaskingFormatter("%(levelname)s %(name)s: %(message)s"))
    log = logging.getLogger("test-logsafe")
    log.addHandler(handler)
    log.propagate = False
    try:
        # As httpx logs a request, with the URL as an argument.
        log.warning('HTTP Request: %s %s "%s"', "POST", f"https://api.telegram.org/bot{TOKEN}/sendMessage", "HTTP/1.1 200 OK")
        log.warning("file: https://api.telegram.org/file/bot%s/photos/1.jpg", TOKEN)
        try:
            raise RuntimeError(f"Server error for url 'https://api.telegram.org/bot{TOKEN}/getUpdates'")
        except RuntimeError:
            log.exception("Telegram polling failed")
    finally:
        log.removeHandler(handler)
    written = out.getvalue()
    assert TOKEN not in written
    assert "https://api.telegram.org/bot***/sendMessage" in written and "file/bot***/photos/1.jpg" in written and "bot***/getUpdates" in written


def test_other_lines_stay_as_they_are():
    assert logsafe.mask("POST http://runner:8090/trains 200 OK") == "POST http://runner:8090/trains 200 OK"
