"""Central logging configuration for the bridge process.

Every module logs through `logging.getLogger(__name__)` rather than
`print()`, so output is timestamped, filterable by level, and (for
exceptions) carries a real traceback. `configure_logging()` is called once,
from `__main__.main()`, before anything else starts.

Verbosity is controlled by the `LOG_LEVEL` env var (default `INFO`) - see
.env.example. The bundled third-party clients (discord.py, stoat.py's
websockets transport, aiohttp) are considerably chattier than this bridge's
own code at DEBUG, so their loggers are pinned to `LOG_LEVEL` only when it's
DEBUG or lower; otherwise they're capped at WARNING regardless of the
bridge's own level, to keep INFO-level output readable.

Secret redaction (issue #59): a `_RedactingFormatter` sits on the stream
handler and scrubs anything sensitive out of every line - message, args, and
exception traceback alike - before it reaches stderr (and hence `docker
logs`). The leak categories it covers, always on, in the order they run:

1. **Known secret values.** `register_config_secrets()` is called from
   `__main__.main()` right after `load_config()` and feeds
   `register_secret_values()` every credential the config resolved - bot
   tokens, the IRC NickServ/OPER passwords, and any userinfo embedded in the
   Mongo URI - plus the 1Password service-account token if one is in the
   environment. Each is replaced by `***` wherever it appears verbatim.
2. **Learned secret values.** A secret the bridge only meets at runtime (a
   webhook it just created) can't be registered up front. Any value caught
   by layer 4 is registered too, so later lines echoing it bare are scrubbed.
3. **Secrets in a URL.** A `/webhooks/<id>/<token>` or
   `/interactions/<id>/<token>` path keeps its id and loses the token (the
   bridge creates webhooks at runtime and discord.py logs the URL at DEBUG),
   and `scheme://user:password@host` userinfo loses the password.
4. **Secret-named fields.** `token`, `secret`, `password`, `authorization`,
   `api_key` and anything containing them (`access_token`, `X-Session-Token`)
   have their value masked in every shape a log line prints one: a dict repr
   (`'token': 'x'`), JSON (`"token": "x"`), a query string or env style
   (`?token=x`, `TOKEN=x`), and a header (`Authorization: Bot x`). This is the
   one that catches a discord.py DEBUG dump of a webhook's HTTP response,
   whose body carries the webhook's `token`.
5. **Credential-shaped strings**, wherever they appear: `Bearer`/`Basic`
   credentials, a Discord bot token (three dot-separated base64 parts) and a
   JWT.
6. **Credential-bearing IRC protocol lines.** The `irc` library logs raw
   `TO SERVER:` / `FROM SERVER:` lines at DEBUG; `OPER`, `PASS`, and
   `NickServ IDENTIFY` carry a password inline regardless of whether that
   exact value was registered, so their argument is pattern-redacted too.

A third, opt-in layer redacts raw platform ids (Discord snowflakes, Stoat
ULIDs) - enable with `LOG_REDACT_IDS=1`. It's off by default because ids are
not credentials and appear in almost every diagnostic line; redacting them
makes live-server debugging much harder.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from urllib.parse import unquote, urlsplit

_DEFAULT_LEVEL = "INFO"

_REDACTED = "***"

# Third-party loggers that are only interesting for deep protocol-level
# debugging - left at WARNING unless the whole bridge is running at DEBUG.
_NOISY_THIRD_PARTY_LOGGERS = ("discord", "aiohttp", "websockets", "irc")

# Verbatim secret strings to scrub from every log line, populated by
# register_secret_values() once config has been resolved, and the same set
# pre-sorted longest-first (so an overlapping substring can't leave a fragment
# behind) - rebuilt on each registration rather than re-sorted per log line.
_secret_values: set[str] = set()
_secret_values_by_length: tuple[str, ...] = ()

# The reactor thread (IRC) and the event loop both log, and a learned secret
# registers from inside a log call - so registration is serialized.
_registry_lock = threading.Lock()
_learned_count = 0

# A registered value shorter than this is ignored - too likely to be a common
# substring (a "/" command prefix, a two-letter oper name) whose blanket
# redaction would mangle unrelated lines rather than protect anything.
_MIN_SECRET_LEN = 5

# Credential-bearing IRC commands as they appear in the `irc` library's raw
# protocol echo - it logs every sent/received line through its logger as
# "TO SERVER: <line>" / "FROM SERVER: <line>" at DEBUG. Three carry a
# password: `OPER <name> <password>`, bare `PASS <password>`, and
# `PRIVMSG NickServ :IDENTIFY [account] <password>` (or a bare `IDENTIFY`).
# Gated on the "SERVER:" marker so this only fires on a real protocol echo -
# an ordinary log line that happens to contain the word "OPER"/"identify" is
# left alone - and, once matched, everything from the credential to
# end-of-line is redacted in one go (`OPER`'s <name> is kept; `IDENTIFY`'s
# optional <account> is not - erring safe beats trying to tell account and
# password apart when the password needn't be the last token).
_IRC_CRED_RE = re.compile(
    r"(SERVER:.*?\b(?:OPER\s+\S+\s+|PASS\s+|IDENTIFY\s+))\S.*$",
    re.IGNORECASE | re.MULTILINE,
)

# A Discord webhook or interaction URL: `/webhooks/<id>/<token>` or
# `/interactions/<id>/<token>/callback`. The token is a secret that the bridge
# creates at runtime, so it is never in the registered config values.
# discord.py logs the full URL at DEBUG, which `LOG_LEVEL=DEBUG` turns on.
# The id and the path stay; only the token goes.
_URL_TOKEN_RE = re.compile(r"(/(?:webhooks|interactions)/\d{15,25}/)[A-Za-z0-9_-]{20,}")

# `scheme://user:password@host` - the password half only.
_URL_USERINFO_RE = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s@/]+(@)", re.IGNORECASE)

# A field whose name says it holds a secret, in any of the shapes a log line
# prints one: a dict repr `'token': 'x'`, JSON `"token": "x"`, a query string
# or env line `?token=x` / `TOKEN=x`, a header `Authorization: Bot x`. The
# name may carry a prefix/suffix (`access_token`, `X-Session-Token`, `tokens`).
# The value is quoted (and may hold spaces) or bare, where a bare value may
# lead with an auth scheme word so `Authorization: Bot x` goes whole.
_SECRET_FIELD_RE = re.compile(
    r"""(?P<key>(?P<q>['"]?)[\w-]*(?:token|secret|passw(?:or)?d|authorization|api[_-]?key)[\w-]*(?P=q))"""
    r"""(?P<sep>\s*[:=]\s*)"""
    r"""(?:'(?P<sq>[^']*)'|"(?P<dq>[^"]*)"|(?P<bare>(?:(?:Bot|Bearer|Basic|Token)\s+)?[^\s,;&}\])'"]+))""",
    re.IGNORECASE,
)

# A field value that isn't a secret (or already isn't visible): Python/JSON
# literals for "nothing", and an earlier pass's own mask.
_NON_SECRET_VALUES = frozenset({"", "none", "null", "true", "false", "***"})

# Credential-shaped strings, caught wherever they appear, name or no name.
# `Bearer`/`Basic` credentials, a Discord bot token (three dot-separated
# base64url parts: user id, timestamp, hmac) and a JWT.
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{16,}")
_BOT_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")

# A secret learned from a field (layer 2) is registered only if it looks like
# a real credential - long and one token - so a field holding a short or
# wordy value ("password: secret") can't turn into blanket redaction of a
# common word. The set is capped so a chatty field can't grow it forever.
_MIN_LEARNED_LEN = 16
_MAX_LEARNED = 2000

# Discord snowflakes (17-20 digits) and Stoat/ULID ids (26 Crockford-base32
# chars). Only consulted when LOG_REDACT_IDS is set.
_SNOWFLAKE_RE = re.compile(r"\b\d{17,20}\b")
_ULID_RE = re.compile(r"\b[0-7][0-9A-HJKMNP-TV-Z]{25}\b")


def register_secret_values(*values: object) -> None:
    """Register credential strings to scrub from all subsequent log output.

    Accepts anything (a `None`, an `int` id, a whole config object's fields);
    only non-empty strings of a plausible length are kept. A Mongo URI is
    additionally split so its embedded `user:pass@` userinfo is redacted even
    though the full URI never appears verbatim in a log line.
    """
    global _secret_values_by_length
    with _registry_lock:
        for value in values:
            if not isinstance(value, str) or len(value) < _MIN_SECRET_LEN:
                continue
            _secret_values.add(value)
            if "://" in value:
                try:
                    split = urlsplit(value)
                except ValueError:
                    continue
                for part in (split.username, split.password):
                    for form in {part, unquote(part)} if part else ():
                        if len(form) >= _MIN_SECRET_LEN:
                            _secret_values.add(form)
        _secret_values_by_length = tuple(sorted(_secret_values, key=len, reverse=True))


def _learn_secret(value: str) -> None:
    """Register a secret first seen in a log line's secret-named field."""
    global _learned_count
    if (
        len(value) < _MIN_LEARNED_LEN
        or any(ch.isspace() for ch in value)
        or value in _secret_values
        or _learned_count >= _MAX_LEARNED
    ):
        return
    _learned_count += 1
    register_secret_values(value)


def _redact_secret_field(match: re.Match[str]) -> str:
    value = match.group("sq")
    quote = "'"
    if value is None:
        value, quote = match.group("dq"), '"'
    if value is None:
        value, quote = match.group("bare"), ""
    if value.strip().lower() in _NON_SECRET_VALUES:
        return match.group(0)
    # Learn the credential itself, not an auth-scheme word in front of it.
    _learn_secret(re.sub(r"^(?:Bot|Bearer|Basic|Token)\s+", "", value, flags=re.IGNORECASE))
    return f"{match.group('key')}{match.group('sep')}{quote}{_REDACTED}{quote}"


def _redact(text: str) -> str:
    for secret in _secret_values_by_length:
        if secret in text:
            text = text.replace(secret, _REDACTED)

    # URL and field passes before the id pass below, which would otherwise
    # split a URL; the field pass before the shape pass so a learned secret is
    # scrubbed everywhere on this same line (the next loop's job, on the line
    # after, if it was found too late for this one).
    text = _URL_TOKEN_RE.sub(lambda m: m.group(1) + _REDACTED, text)
    text = _URL_USERINFO_RE.sub(lambda m: m.group(1) + _REDACTED + m.group(2), text)
    text = _SECRET_FIELD_RE.sub(_redact_secret_field, text)
    for secret in _secret_values_by_length:
        if secret in text:
            text = text.replace(secret, _REDACTED)
    text = _AUTH_SCHEME_RE.sub(lambda m: m.group(1) + " " + _REDACTED, text)
    text = _BOT_TOKEN_RE.sub(_REDACTED, text)
    text = _JWT_RE.sub(_REDACTED, text)
    text = _IRC_CRED_RE.sub(lambda m: m.group(1) + _REDACTED, text)

    if _redact_ids_enabled():
        text = _SNOWFLAKE_RE.sub(_REDACTED, text)
        text = _ULID_RE.sub(_REDACTED, text)

    return text


def _redact_ids_enabled() -> bool:
    return os.environ.get("LOG_REDACT_IDS", "").strip().lower() in ("1", "true", "yes", "on")


class _RedactingFormatter(logging.Formatter):
    """Formats a record normally, then scrubs secrets from the whole line -
    message, args, and any appended exception/stack trace included."""

    def format(self, record: logging.LogRecord) -> str:
        return _redact(super().format(record))


def configure_logging(level: str | None = None) -> None:
    level_name = (level or os.environ.get("LOG_LEVEL") or _DEFAULT_LEVEL).upper()
    resolved = logging.getLevelName(level_name)
    if not isinstance(resolved, int):
        resolved = logging.INFO
        level_name = "INFO"

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        _RedactingFormatter(
            fmt="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )

    root = logging.getLogger()
    root.setLevel(resolved)
    root.handlers.clear()
    root.addHandler(handler)

    if resolved > logging.DEBUG:
        for name in _NOISY_THIRD_PARTY_LOGGERS:
            logging.getLogger(name).setLevel(logging.WARNING)

    logging.getLogger(__name__).info("logging configured at %s", level_name)


def register_config_secrets(config: object) -> None:
    """Pull every credential out of a resolved `BridgeConfig` and register it
    for redaction. Tolerant of a partial/duck-typed object so tests can pass a
    stub."""
    for connector in (
        *getattr(config, "discord", []),
        *getattr(config, "stoat", []),
    ):
        register_secret_values(getattr(connector, "bot_token", None))
    for connector in getattr(config, "irc", []):
        register_secret_values(
            getattr(connector, "nickserv_password", None),
            getattr(connector, "oper_password", None),
        )
    mongo = getattr(config, "mongo", None)
    if mongo is not None:
        register_secret_values(getattr(mongo, "uri", None))
    register_secret_values(
        os.environ.get("OP_SERVICE_ACCOUNT_TOKEN"),
        os.environ.get("MONGO__URI"),
        os.environ.get("MONGODB_URI"),
    )
