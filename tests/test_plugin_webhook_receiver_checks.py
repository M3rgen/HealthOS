"""Plugin webhook receiver checks before any delivery: replay keys, media, tokens, rates."""

from types import SimpleNamespace

import pytest

from app.core.plugin_operation_errors import IngressError
from app.services.providers import plugin_webhooks as webhooks
from app.services.providers.plugin_webhooks import ReceiverPolicy, SourceReplay

PLUGIN = "example.receiver"
TOKEN = "t" * 40


def _code(raised):
    return raised.value.status_code, str(raised.value)


@pytest.mark.parametrize(
    "options",
    [{"timestamp_header": b"x-time"}, {"nonce_header": b"x-nonce"}, {"skew_seconds": 0}],
)
def test_replay_policy_needs_paired_headers_and_a_positive_skew(options):
    with pytest.raises(ValueError, match="invalid_replay_policy"):
        SourceReplay(**options)


REPLAY = SourceReplay(b"X-Delivery", b"X-Time", b"X-Nonce", skew_seconds=60)


def test_replay_keys_hash_the_delivery_and_nonce_headers():
    headers = [(b"x-delivery", b"d-1"), (b"x-time", b"1000"), (b"x-nonce", b"n-1")]
    key, nonce = REPLAY.keys(headers, 1030)
    assert key.startswith("id:") and len(key) == 67
    assert nonce.startswith("nonce:") and len(nonce) == 70
    assert REPLAY.keys(headers, 1030) == (key, nonce)
    assert SourceReplay().keys(headers, 1030) == (None, None)


@pytest.mark.parametrize(
    ("headers", "code"),
    [
        ([(b"x-time", b"1000"), (b"x-nonce", b"n")], "invalid_delivery_metadata"),
        (
            [
                (b"x-delivery", b"a"),
                (b"x-delivery", b"b"),
                (b"x-time", b"1000"),
                (b"x-nonce", b"n"),
            ],
            "invalid_delivery_metadata",
        ),
        ([(b"x-delivery", b"x" * 257), (b"x-time", b"1000")], "invalid_delivery_metadata"),
        ([(b"x-delivery", b"d"), (b"x-time", b"900"), (b"x-nonce", b"n")], "delivery_expired"),
        ([(b"x-delivery", b"d"), (b"x-time", b"-1000"), (b"x-nonce", b"n")], "delivery_expired"),
        ([(b"x-delivery", b"d"), (b"x-time", b"1" * 13), (b"x-nonce", b"n")], "delivery_expired"),
        ([(b"x-delivery", b"d"), (b"x-time", b"1000")], "invalid_delivery_metadata"),
    ],
    ids=["no-delivery", "two-deliveries", "long", "old", "signed", "long-time", "no-nonce"],
)
def test_malformed_or_expired_replay_headers_are_refused(headers, code):
    with pytest.raises(IngressError) as raised:
        REPLAY.keys(headers, 1000)
    assert _code(raised) == (400, code)


def test_media_type_is_checked_against_the_policy():
    policy = ReceiverPolicy(media_types=("application/json",), allow_missing_media=False)
    headers = [(b"Content-Type", b"Application/JSON; charset=utf-8")]
    assert webhooks.check_media(headers, policy) == "application/json"
    assert webhooks.check_media([], ReceiverPolicy()) == "application/octet-stream"
    for headers in (
        [],
        [(b"content-type", b"application/json"), (b"content-type", b"text/plain")],
        [(b"content-type", b"; charset=utf-8")],
        [(b"content-type", b"x/" + b"y" * 200)],
        [(b"content-type", b"text/plain")],
    ):
        with pytest.raises(IngressError) as raised:
            webhooks.check_media(headers, policy)
        assert _code(raised) == (415, "unsupported_media")


def _descriptor(local_id="inbound", rate=100):
    return SimpleNamespace(
        interface="webhooks",
        registration=SimpleNamespace(local_id=local_id),
        options={"secret": "receiver_token", "requests_per_minute": rate},
    )


def _receiver(token=TOKEN, *, descriptors=None):
    published = {PLUGIN: SimpleNamespace(descriptors=descriptors or (_descriptor(),))}
    host = SimpleNamespace(registry=SimpleNamespace(snapshot=lambda: published))
    asked = []

    async def secret(plugin, name):
        asked.append((plugin, name))
        if isinstance(token, Exception):
            raise token
        return token

    async def policy(plugin, handler):
        return ReceiverPolicy()

    receiver = webhooks.PluginWebhooks(host, secret=secret, policy=policy)
    return receiver, published, asked


async def test_private_receiver_accepts_its_header_token():
    receiver, _published, asked = _receiver()
    headers = [(b"x-healthos-webhook-token", TOKEN.encode())]
    await receiver.credentials(PLUGIN, _descriptor(), headers, ReceiverPolicy(), public=False)
    assert asked == [(PLUGIN, "receiver_token")]


async def test_public_receiver_accepts_only_a_bearer_token():
    receiver, _published, _asked = _receiver()
    good = [(b"authorization", b"Bearer " + TOKEN.encode())]
    await receiver.credentials(PLUGIN, _descriptor(), good, ReceiverPolicy(), public=True)
    for headers in (
        [(b"authorization", b"Basic " + TOKEN.encode())],
        [(b"authorization", TOKEN.encode())],
        [(b"x-healthos-webhook-token", TOKEN.encode())],
    ):
        with pytest.raises(IngressError) as raised:
            await receiver.credentials(
                PLUGIN, _descriptor(), headers, ReceiverPolicy(), public=True
            )
        assert _code(raised) == (401, "invalid_credentials")


@pytest.mark.parametrize("token", [None, "", "s" * 31, LookupError("synthetic")])
async def test_public_receiver_without_a_strong_token_is_unconfigured(token):
    receiver, _published, _asked = _receiver(token)
    headers = [(b"authorization", b"Bearer " + b"s" * 31)]
    with pytest.raises(IngressError) as raised:
        await receiver.credentials(PLUGIN, _descriptor(), headers, ReceiverPolicy(), public=True)
    assert _code(raised) == (503, "receiver_unconfigured")


async def test_unauthorized_requests_spend_their_own_rate_budget():
    receiver, _published, _asked = _receiver()
    policy = ReceiverPolicy(unauthorized_per_minute=1)
    wrong = [(b"x-healthos-webhook-token", b"wrong")]
    with pytest.raises(IngressError) as raised:
        await receiver.credentials(PLUGIN, _descriptor(), wrong, policy, public=False)
    assert _code(raised) == (401, "invalid_credentials")
    with pytest.raises(IngressError) as raised:
        await receiver.credentials(PLUGIN, _descriptor(), wrong, policy, public=False)
    assert _code(raised) == (429, "receiver_rate_limit")
    # The authorized budget is separate.
    right = [(b"x-healthos-webhook-token", TOKEN.encode())]
    await receiver.credentials(PLUGIN, _descriptor(), right, policy, public=False)


def test_rate_buckets_of_withdrawn_handlers_are_dropped():
    receiver, published, _asked = _receiver()
    receiver.charge(PLUGIN, "inbound", True, 5)
    receiver.charge("example.gone", "inbound", True, 5)
    receiver.charge(PLUGIN, "retired", True, 5)
    published[PLUGIN] = SimpleNamespace(descriptors=(_descriptor("other"),))
    receiver.charge(PLUGIN, "other", True, 5)
    assert set(receiver._budgets) == {(PLUGIN, "other", True)}
