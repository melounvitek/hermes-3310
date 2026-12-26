"""One TLS WebSocket per instance. Control messages are text. Binary messages start with
16 bytes of connection-local call UUID and one media type byte; only the PBX may send DTMF.
"""
import logging

# websockets logs frames at DEBUG, including credentials, keypad digits and voice.
_wire_log = logging.Logger("phone.wire")
_wire_log.disabled = True
OPTIONS = dict(logger=_wire_log, compression=None, max_size=4096, ping_interval=5, ping_timeout=5,
               open_timeout=5, close_timeout=1)
