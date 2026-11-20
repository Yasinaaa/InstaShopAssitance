"""Unified login от Meta: graph.facebook.com, токен системного пользователя, ID аккаунта."""

import dataclasses
import json

import httpx
import respx

from app.instagram import InstagramClient, parse_webhook
from app.main import create_app

from .test_instagram import BUSINESS, CUSTOMER, wrap

FB = "https://graph.facebook.com/v25.0"


def unified(settings, **extra):
    return dataclasses.replace(settings, ig_access_token="EAAsystemusertoken", **extra)


def test_host_chosen_by_token(settings):
    http = httpx.AsyncClient()
    assert InstagramClient(settings, http).host == "https://graph.instagram.com"
    assert InstagramClient(unified(settings), http).host == "https://graph.facebook.com"
    assert InstagramClient(dataclasses.replace(settings, graph_host="graph.facebook.com"), http).unified


def test_startup_discovers_account_and_subscribes(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{FB}/debug_token").mock(return_value=httpx.Response(200, json={"data": {}}))
            discover = mock.get(f"{FB}/me/assigned_instagram_accounts").mock(
                return_value=httpx.Response(200, json={"data": [{"id": BUSINESS, "username": "little_panda"}]})
            )
            subscribe = mock.post(f"{FB}/{BUSINESS}/subscribed_apps").mock(
                return_value=httpx.Response(200, json={"success": True})
            )
            async with httpx.AsyncClient() as http:
                client = InstagramClient(unified(settings), http)
                await client.prepare()
            assert discover.called and client.account_id == BUSINESS
            assert subscribe.calls[0].request.url.params["subscribed_fields"] == "messages"

    run(scenario())


def test_wrong_ig_user_id_is_replaced_from_token(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{FB}/1144157828258637").mock(return_value=httpx.Response(400, json={"error": {}}))
            mock.get(f"{FB}/debug_token").mock(
                return_value=httpx.Response(
                    200,
                    json={"data": {"granular_scopes": [
                        {"scope": "ads_read", "target_ids": ["999"]},
                        {"scope": "instagram_manage_messages", "target_ids": [BUSINESS]},
                    ]}},
                )
            )
            mock.get(f"{FB}/{BUSINESS}").mock(
                return_value=httpx.Response(200, json={"id": BUSINESS, "username": "little_panda"})
            )
            subscribe = mock.post(f"{FB}/{BUSINESS}/subscribed_apps").mock(
                return_value=httpx.Response(200, json={"success": True})
            )
            async with httpx.AsyncClient() as http:
                client = InstagramClient(unified(settings, ig_user_id="1144157828258637"), http)
                await client.prepare()
            assert client.account_id == BUSINESS and subscribe.called

    run(scenario())


def test_send_uses_account_id_on_facebook_host(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            send = mock.post(f"{FB}/{BUSINESS}/messages").mock(
                return_value=httpx.Response(200, json={"message_id": "m1"})
            )
            async with httpx.AsyncClient() as http:
                client = InstagramClient(unified(settings), http)
                [msg] = parse_webhook(wrap({"mid": "x", "text": "Привет"}))
                client.learn_account_id(msg.business_id)  # ID пришёл в вебхуке
                assert await client.send_text(CUSTOMER, "Здравствуй!") == ["m1"]
            body = json.loads(send.calls[0].request.content)
            assert body["recipient"]["id"] == CUSTOMER
            assert send.calls[0].request.headers["authorization"] == "Bearer EAAsystemusertoken"

    run(scenario())


def test_app_starts_even_if_discovery_fails(settings):
    from fastapi.testclient import TestClient

    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__regex=r"https://graph\.facebook\.com/.*").mock(return_value=httpx.Response(400, json={}))
        with TestClient(create_app(unified(settings))) as client:
            assert client.get("/health").status_code == 200
