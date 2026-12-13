"""Show the account before accepting a device login."""
import base64
from datetime import timedelta
import json
from unittest.mock import AsyncMock, patch

import pytest
pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.helpers import aiohttp_client  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.chatgpt_usage.api import (  # noqa: E402
    DeviceAuthorizationPending, DeviceCode, OpenAIAuthClient, ProviderConnectionError,
    credentials_from_entry, credentials_from_token_response, credentials_to_entry_data,
)
from custom_components.chatgpt_usage.const import DEVICE_CODE_URL  # noqa: E402


def device_code(code='CODE'):
    return DeviceCode('id-' + code, code, 5, dt_util.utcnow() + timedelta(minutes=15))


@pytest.fixture
def remote_entry(hass):
    entry = MockConfigEntry(
        domain='chatgpt_usage', title='ChatGPT Usage', unique_id='remote:workspace-1:user-1',
        data={'provider': 'remote', **credentials_to_entry_data(credentials())},
    )
    entry.add_to_hass(hass)
    return entry


async def start_reauth(hass, entry):
    return await hass.config_entries.flow.async_init(
        entry.domain, context={'source': 'reauth', 'entry_id': entry.entry_id}, data=entry.data,
    )


def token(payload):
    return 'header.' + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip('=') + '.signature'


def credentials(user='user-1'):
    return credentials_from_token_response({
        'access_token': token({'chatgpt_account_id': 'workspace-1', 'exp': 9999999999}),
        'refresh_token': 'secret',
        'id_token': token({'email': 'user@example.com', 'https://api.openai.com/auth': {'chatgpt_user_id': user}}),
    })


def test_email_roundtrip_and_legacy_entry():
    creds = credentials()
    data = credentials_to_entry_data(creds)
    assert data['email'] == 'user@example.com'
    del data['email']
    assert credentials_from_entry(MockConfigEntry(domain='chatgpt_usage', data=data)).email == creds.email


@pytest.mark.asyncio
async def test_device_login_confirms_identity(hass, enable_custom_integrations):
    client = AsyncMock()
    client.async_request_device_code.return_value = device_code()
    client.async_exchange_device_code.return_value = credentials()
    client.async_get_accounts.return_value = ()
    client.async_get_usage.return_value = (None, credentials())
    with patch('custom_components.chatgpt_usage.config_flow.OpenAIAuthClient', return_value=client), patch('custom_components.chatgpt_usage.async_setup_entry', AsyncMock(return_value=True)):
        result = await hass.config_entries.flow.async_init('chatgpt_usage', context={'source': 'user'})
        result = await hass.config_entries.flow.async_configure(result['flow_id'], {'provider': 'remote'})
        assert result['step_id'] == 'device'
        result = await hass.config_entries.flow.async_configure(result['flow_id'])
        client.async_request_device_code.assert_awaited_once()
        client.async_poll_device_code.assert_not_called()
        result = await hass.config_entries.flow.async_configure(result['flow_id'], {'action': 'confirm'})
        assert result['step_id'] == 'confirm_account'
        assert result['description_placeholders']['account'] == 'user@example.com'
        result = await hass.config_entries.flow.async_configure(result['flow_id'], {})
        assert result['type'] == 'create_entry'
        assert result['title'] == 'ChatGPT Usage (user@example.com)'
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_reauth_shows_expected_account_and_rejects_other_user(hass, enable_custom_integrations, remote_entry):
    client = AsyncMock()
    client.async_request_device_code.return_value = device_code()
    client.async_exchange_device_code.return_value = credentials('other-user')
    client.async_get_accounts.return_value = ()
    with patch('custom_components.chatgpt_usage.config_flow.OpenAIAuthClient', return_value=client):
        result = await start_reauth(hass, remote_entry)
        assert result['step_id'] == 'reauth_confirm'
        assert result['description_placeholders']['account'] == 'user@example.com'
        assert 'user_code' not in result['description_placeholders']
        result = await hass.config_entries.flow.async_configure(result['flow_id'])
        client.async_request_device_code.assert_not_called()
        result = await hass.config_entries.flow.async_configure(result['flow_id'], {})
        assert result['step_id'] == 'reauth_device'
        assert result['description_placeholders']['account'] == 'user@example.com'
        result = await hass.config_entries.flow.async_configure(result['flow_id'], {'action': 'confirm'})
        assert result['reason'] == 'wrong_account'
        client.async_get_usage.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('submit', [None, {'action': 'confirm'}])
async def test_expired_code_is_never_displayed_or_polled(
    hass, enable_custom_integrations, remote_entry, freezer, submit,
):
    client = AsyncMock()
    client.async_request_device_code.side_effect = lambda: device_code('FIRST')
    with patch('custom_components.chatgpt_usage.config_flow.OpenAIAuthClient', return_value=client):
        flow = hass.config_entries.flow
        flow_id = (await start_reauth(hass, remote_entry))['flow_id']
        freezer.tick(timedelta(hours=3))
        client.async_request_device_code.assert_not_called()
        result = await flow.async_configure(flow_id, {})
        assert result['description_placeholders']['user_code'] == 'FIRST'
        assert result['description_placeholders']['expires_at']
        freezer.tick(timedelta(minutes=15))
        result = await flow.async_configure(flow_id, submit)
        assert result['step_id'] == 'reauth_confirm'
        assert result['errors'] == {'base': 'device_code_expired'}
        assert 'user_code' not in result['description_placeholders']
        client.async_poll_device_code.assert_not_called()
        client.async_request_device_code.assert_awaited_once()
        client.async_request_device_code.side_effect = lambda: device_code('NEXT')
        result = await flow.async_configure(flow_id, {})
        assert result['description_placeholders']['user_code'] == 'NEXT'
        assert result['description_placeholders']['account'] == 'user@example.com'


@pytest.mark.asyncio
async def test_replace_pending_code_and_reconnect_same_entry(hass, enable_custom_integrations, remote_entry):
    first, second = device_code('FIRST'), device_code('SECOND')
    client = AsyncMock()
    client.async_request_device_code.side_effect = [first, ProviderConnectionError, second]
    client.async_poll_device_code.side_effect = [DeviceAuthorizationPending, {}]
    client.async_exchange_device_code.return_value = credentials()
    client.async_get_accounts.return_value = ()
    client.async_get_usage.return_value = (None, credentials())
    with patch('custom_components.chatgpt_usage.config_flow.OpenAIAuthClient', return_value=client), patch(
        'custom_components.chatgpt_usage.async_setup_entry', AsyncMock(return_value=True)
    ):
        flow = hass.config_entries.flow
        flow_id = (await start_reauth(hass, remote_entry))['flow_id']
        await flow.async_configure(flow_id, {})
        pending = await flow.async_configure(flow_id, {'action': 'confirm'})
        assert pending['errors'] == {'base': 'authorization_pending'}
        assert pending['description_placeholders']['user_code'] == 'FIRST'
        retry = await flow.async_configure(flow_id, {'action': 'new_code'})
        assert retry['errors'] == {'base': 'cannot_connect'}
        assert retry['step_id'] == 'reauth_confirm'
        assert 'user_code' not in retry['description_placeholders']
        client.async_poll_device_code.assert_awaited_once_with(first)
        result = await flow.async_configure(flow_id, {})
        assert result['description_placeholders']['user_code'] == 'SECOND'
        result = await flow.async_configure(flow_id, {'action': 'confirm'})
        client.async_poll_device_code.assert_awaited_with(second)
        assert result['step_id'] == 'confirm_account'
        assert (await flow.async_configure(flow_id, {}))['reason'] == 'reauth_successful'
        await hass.async_block_till_done()
        assert hass.config_entries.async_entries('chatgpt_usage') == [remote_entry]


@pytest.mark.asyncio
@pytest.mark.parametrize('extra,seconds', [({}, 900), ({'expires_in': '60'}, 60), ({'expires_in': 3600}, 900)])
async def test_device_code_deadline(hass, aioclient_mock, freezer, extra, seconds):
    aioclient_mock.post(DEVICE_CODE_URL, json={'device_auth_id': 'id', 'user_code': 'CODE', **extra})
    client = OpenAIAuthClient(aiohttp_client.async_get_clientsession(hass))
    code = await client.async_request_device_code()
    assert code.expires_at == dt_util.utcnow() + timedelta(seconds=seconds)
