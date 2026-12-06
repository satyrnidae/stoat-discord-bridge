"""logging_setup.py's secret redaction (issue #59).

Exercises `_RedactingFormatter` end to end - a real `LogRecord` formatted
through it - so message, %-args, and exception tracebacks are all covered.
"""

from __future__ import annotations

import logging

import pytest

from stoat_discord_bridge import logging_setup
from stoat_discord_bridge.logging_setup import (
    _RedactingFormatter,
    register_config_secrets,
    register_secret_values,
)


@pytest.fixture(autouse=True)
def _clean_secret_registry(monkeypatch):
    monkeypatch.setattr(logging_setup, "_secret_values", set())
    monkeypatch.setattr(logging_setup, "_secret_values_by_length", ())
    monkeypatch.setattr(logging_setup, "_learned_count", 0)
    monkeypatch.delenv("LOG_REDACT_IDS", raising=False)


def _format(msg, *args, exc_info=None, name="stoat_discord_bridge.test"):
    record = logging.LogRecord(
        name=name,
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=exc_info,
    )
    return _RedactingFormatter(fmt="%(levelname)s %(name)s: %(message)s").format(record)


def test_registered_token_is_redacted_in_message_and_args():
    register_secret_values("super-secret-bot-token")
    assert "super-secret-bot-token" not in _format("token is %s", "super-secret-bot-token")
    assert "super-secret-bot-token" not in _format("token is super-secret-bot-token inline")
    assert "***" in _format("token is %s", "super-secret-bot-token")


def test_short_values_are_not_registered():
    register_secret_values("/", "!?", "abcd")
    out = _format("prefix is %s and %s", "/", "abcd")
    assert out.endswith("prefix is / and abcd")


def test_irc_oper_line_password_is_redacted_even_if_not_registered():
    out = _format("[irc:net] TO SERVER: %s", "OPER bridgeadmin hunter2public")
    assert "hunter2public" not in out
    assert "OPER bridgeadmin ***" in out


def test_ordinary_lines_mentioning_oper_are_left_alone():
    # The password patterns are end-of-line anchored so status/info lines that
    # merely contain the word aren't mangled.
    for line in (
        "[irc:net] OPER confirmed",
        "[irc:net] OPER confirmed - applying +P to #chan, #other",
        "[irc:net] WHOIS for someone timed out - treating as not-oper",
    ):
        assert _format("%s", line).endswith(line)


def test_bare_pass_line_is_redacted():
    out = _format("TO SERVER: PASS s3rv3rp4ss")
    assert "s3rv3rp4ss" not in out
    assert "PASS ***" in out


def test_nickserv_identify_password_is_redacted():
    with_account = _format("TO SERVER: PRIVMSG NickServ :IDENTIFY botnick nickservpw123")
    assert "nickservpw123" not in with_account
    assert "IDENTIFY ***" in with_account

    without_account = _format("TO SERVER: PRIVMSG NickServ :IDENTIFY nickservpw123")
    assert "nickservpw123" not in without_account
    assert "IDENTIFY ***" in without_account


def test_identify_redacts_the_whole_tail_not_just_the_last_token():
    # Everything after IDENTIFY goes, so the password is scrubbed even when
    # it isn't the final token.
    out = _format("TO SERVER: PRIVMSG NickServ :IDENTIFY nickservpw123 trailing junk")
    assert "nickservpw123" not in out
    assert "IDENTIFY ***" in out


def test_identify_outside_a_protocol_echo_is_left_alone():
    line = "could not identify user someone in the roster"
    assert _format("%s", line).endswith(line)


def test_exception_traceback_is_redacted():
    register_secret_values("tok-in-traceback-value")
    try:
        raise RuntimeError("auth failed for tok-in-traceback-value")
    except RuntimeError:
        import sys

        out = _format("relay failed", exc_info=sys.exc_info())
    assert "tok-in-traceback-value" not in out
    assert "Traceback" in out


def test_ids_are_kept_by_default_but_redacted_when_opted_in(monkeypatch):
    snowflake = "123456789012345678"
    ulid = "01J8ZQK7N3AB2CD4EF6GH8JK9M"
    line = f"linked channel {snowflake} to {ulid}"

    assert snowflake in _format("%s", line)

    monkeypatch.setenv("LOG_REDACT_IDS", "1")
    redacted = _format("%s", line)
    assert snowflake not in redacted
    assert ulid not in redacted


def test_mongo_uri_userinfo_is_redacted_from_a_partial_uri_log():
    register_secret_values("mongodb://bridgeuser:s3cretp%40ss@db.example:27017/bridge")
    # A line that logs only the host part still leaks nothing, and a line that
    # happens to echo the decoded password is caught too.
    assert "s3cretp@ss" not in _format("mongo auth: user=%s pw=%s", "bridgeuser", "s3cretp@ss")
    assert "bridgeuser" not in _format("connecting as %s", "bridgeuser")


def test_register_config_secrets_pulls_from_a_duck_typed_config():
    class _C:
        class _Conn:
            def __init__(self, **kw):
                self.__dict__.update(kw)

        discord = [_Conn(bot_token="discord-token-abcdef")]
        stoat = [_Conn(bot_token="stoat-token-ghijkl")]
        irc = [_Conn(nickserv_password="ns-pw-mnopqr", oper_password="oper-pw-stuvwx")]
        mongo = _Conn(uri="mongodb://localhost:27017")

    register_config_secrets(_C())
    out = _format(
        "%s %s %s %s",
        "discord-token-abcdef",
        "stoat-token-ghijkl",
        "ns-pw-mnopqr",
        "oper-pw-stuvwx",
    )
    for secret in ("discord-token-abcdef", "stoat-token-ghijkl", "ns-pw-mnopqr", "oper-pw-stuvwx"):
        assert secret not in out


_WEBHOOK_TOKEN = "FAKE-TOKEN-FAKE-TOKEN-FAKE-TOKEN-FAKE-TOKEN-FAKE-TOKEN-FAKE-TOKEN-FAKE"


def test_webhook_url_token_is_redacted_but_the_id_is_kept():
    url = f"https://discord.com/api/v10/webhooks/1234567890123456789/{_WEBHOOK_TOKEN}?wait=true"

    out = _format("Webhook ID 1234567890123456789 with POST %s has returned status code 200", url)

    assert _WEBHOOK_TOKEN not in out
    assert "/webhooks/1234567890123456789/***?wait=true" in out


def test_webhook_url_token_is_redacted_in_a_traceback():
    try:
        raise RuntimeError(f"POST https://discord.com/api/webhooks/1234567890123456789/{_WEBHOOK_TOKEN} failed")
    except RuntimeError:
        import sys

        out = _format("send failed", exc_info=sys.exc_info())

    assert _WEBHOOK_TOKEN not in out


def test_webhook_token_is_redacted_even_when_id_redaction_is_on(monkeypatch):
    monkeypatch.setenv("LOG_REDACT_IDS", "1")

    out = _format(f"POST /webhooks/1234567890123456789/{_WEBHOOK_TOKEN}")

    assert _WEBHOOK_TOKEN not in out


def test_a_short_path_after_webhooks_is_left_alone():
    assert _format("GET /webhooks/guild/list") == "INFO stoat_discord_bridge.test: GET /webhooks/guild/list"


# --- generalized layers: secret-named fields, URLs, credential shapes --------

_LONG = "FAKE-TOKEN-FAKE-TOKEN-FAKE-TOKEN-FAKE-TOKEN-FAKE-TOKEN-FAKE-TOKEN-FAKE"
# Repeating base64url characters in the three-part bot-token shape: matches the
# redaction regex without resembling a real token to secret scanners.
_BOT_TOKEN = "AAAAAAAAAAAAAAAAAAAAAAAA.BBBBBB.CCCCCCCCCCCCCCCCCCCCCCCCCCC"


def test_webhook_response_dump_token_field_is_redacted():
    # The real leak: discord.py's DEBUG dump of a create/list-webhooks response.
    body = (
        "POST https://discord.com/api/v10/channels/814279082606592020/webhooks "
        "has received {'id': '1579141404590866433', 'type': 1, "
        f"'guild_id': '241971018040737792', 'name': 'bridge', 'token': '{_LONG}', "
        "'application_id': '1021192613090558002'}"
    )

    out = _format("%s", body)

    assert _LONG not in out
    assert "'token': '***'" in out
    assert "'id': '1579141404590866433'" in out  # ids are not credentials


@pytest.mark.parametrize(
    "line, expected",
    [
        ('{"token": "%s"}', '{"token": "***"}'),
        ("GET /x?token=%s&wait=true", "GET /x?token=***&wait=true"),
        ("TOKEN=%s", "TOKEN=***"),
        ("{'access_token': '%s', 'expires_in': 3600}", "{'access_token': '***', 'expires_in': 3600}"),
        ("{'client_secret': '%s'}", "{'client_secret': '***'}"),
        ("password: %s", "password: ***"),
        ("X-Api-Key: %s", "X-Api-Key: ***"),
    ],
)
def test_secret_named_field_is_masked_in_every_shape(line, expected):
    out = _format("%s", line % _LONG)
    assert _LONG not in out
    assert out.endswith(expected)


def test_authorization_header_goes_whole_including_the_scheme_word():
    out = _format("Authorization: Bot %s", _LONG)
    assert _LONG not in out
    assert out.endswith("Authorization: ***")


def test_already_masked_and_empty_fields_are_left_alone():
    for line in ("{'token': '***'}", "{'token': None}", "{'password': ''}", "secret=null"):
        assert _format("%s", line).endswith(line)


def test_prose_mentioning_a_secret_word_is_left_alone():
    for line in (
        "Improper token has been passed.",
        "token expired for user someone",
        "no password configured",
    ):
        assert _format("%s", line).endswith(line)


def test_interaction_url_token_is_redacted_but_the_id_is_kept():
    out = _format(f"POST /api/v10/interactions/1234567890123456789/{_LONG}/callback")
    assert _LONG not in out
    assert "/interactions/1234567890123456789/***/callback" in out


def test_url_userinfo_password_is_redacted_without_being_registered():
    out = _format("connecting to mongodb://bridgeuser:s3cretp4ssw0rd@db.example:27017/bridge")
    assert "s3cretp4ssw0rd" not in out
    assert "mongodb://bridgeuser:***@db.example:27017/bridge" in out


def test_bearer_credential_is_redacted_without_a_field_name():
    out = _format("sending Bearer %s upstream", _LONG)
    assert _LONG not in out
    assert "Bearer ***" in out


def test_discord_bot_token_shape_is_redacted_anywhere():
    out = _format("startup failed with %s", _BOT_TOKEN)
    assert _BOT_TOKEN not in out


def test_jwt_shape_is_redacted_anywhere():
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r"
    assert jwt not in _format("session %s", jwt)


def test_dotted_logger_and_module_names_are_not_mistaken_for_tokens():
    line = "stoat_discord_bridge.services.discord_service.receiver: relayed"
    assert _format("%s", line).endswith(line)


def test_a_secret_learned_from_a_field_is_scrubbed_when_it_appears_bare_later():
    _format("{'token': '%s'}", _LONG)

    out = _format("rotating webhook with %s", _LONG)

    assert _LONG not in out


def test_short_field_values_are_not_learned_as_blanket_secrets():
    _format("password: hunter22")  # field is masked, but the word isn't registered

    assert _format("hunter22 is a fine word").endswith("hunter22 is a fine word")


def test_learned_secrets_are_capped(monkeypatch):
    monkeypatch.setattr(logging_setup, "_learned_count", logging_setup._MAX_LEARNED)

    _format("{'token': '%s'}", _LONG)

    assert _LONG not in logging_setup._secret_values
