import os
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright

import checkin
from utils.anyrouter import CheckinResult, check_in_on_page
from utils.config import AccountConfig, AppConfig

MOCK_DOMAIN = 'https://anyrouter.test'

LOGIN_HTML = """
<form>
  <input name="username"><input name="password" type="password">
  <button type="submit">登录</button>
</form>
<script>
history.replaceState(null, '', '/sign-in?redirect=%2Fprofile')
document.querySelector('form').onsubmit = async (event) => {
  event.preventDefault()
  const response = await fetch('/api/user/login', {method: 'POST'})
  if (response.ok) location.href = '/profile'
}
</script>
"""

PROFILE_HTML = """
<h3>每日签到</h3>
<button hidden>立即签到</button>
<script>
const button = document.querySelector('button')
fetch('/api/user/self')
async function updateStatus() {
  const result = await fetch('/api/user/checkin?month=2026-11').then(r => r.json())
  if (!result.data.enabled) return
  button.hidden = false
  button.disabled = result.data.stats.checked_in_today
  button.textContent = button.disabled ? '已签到' : '立即签到'
}
button.onclick = async () => {
  const result = await fetch('/api/user/checkin', {method: 'POST'}).then(r => r.json())
  if (result.success) await updateStatus()
}
updateStatus()
</script>
"""


@pytest.mark.parametrize(
	('mode', 'success_expected', 'posts_expected', 'retry_expected'),
	[
		('available', True, 1, False),
		('already checked', True, 0, False),
		('disabled', False, 0, False),
		('rejected', False, 1, False),
		('rate limited', False, 1, False),
		('upstream unavailable', False, 1, True),
		('login rejected', False, 0, False),
	],
)
async def test_new_checkin_against_mock_website(mode, success_expected, posts_expected, retry_expected):
	async with async_playwright() as playwright:
		channel = os.getenv('CHECKIN_TEST_BROWSER_CHANNEL')
		if not channel and not Path(playwright.chromium.executable_path).exists():
			pytest.skip('Install Playwright Chromium to run browser integration tests')
		browser = await playwright.chromium.launch(channel=channel)
		page = await browser.new_page()
		authenticated = False
		checked = mode == 'already checked'
		posts = 0

		async def route_mock(route):
			nonlocal authenticated, checked, posts
			url = urlsplit(route.request.url)
			if url.netloc != 'anyrouter.test':
				await route.abort()
			elif url.path in ('/sign-in', '/profile'):
				await route.fulfill(
					content_type='text/html; charset=utf-8', body=LOGIN_HTML if not authenticated else PROFILE_HTML
				)
			elif url.path == '/api/user/login':
				authenticated = mode != 'login rejected'
				await route.fulfill(status=200 if authenticated else 401, json={'success': authenticated})
			elif url.path == '/api/user/self' and authenticated:
				await route.fulfill(json={'success': True, 'data': {'id': 7, 'quota': 20 if checked else 10}})
			elif url.path == '/api/user/checkin' and authenticated:
				if route.request.method == 'POST':
					posts += 1
					status = {'rejected': 403, 'rate limited': 429, 'upstream unavailable': 503}.get(mode, 200)
					checked = status == 200
					await route.fulfill(status=status, json={'success': checked, 'data': {'quota_awarded': 10}})
				else:
					data = {'enabled': mode != 'disabled', 'stats': {'checked_in_today': checked}}
					await route.fulfill(json={'success': True, 'data': data})
			else:
				await route.abort()

		try:
			await page.route('**/*', route_mock)
			success, before, after, retryable = await check_in_on_page(
				page, MOCK_DOMAIN, 'dummy@example.test', 'dummy', 3_000
			)
		finally:
			await browser.close()

	assert success is success_expected
	assert posts == posts_expected
	assert retryable is retry_expected
	if mode == 'available':
		assert before is not None
		assert after is not None
		assert before['quota'] == 10
		assert after['quota'] == 20


@pytest.mark.parametrize(
	('name', 'matches', 'calls'), [('chosen', 1, 1), ('chosen', 2, 0), ('missing', 0, 0), ('', 0, 0)]
)
async def test_single_account_requires_an_exact_unique_match(monkeypatch, name, matches, calls):
	accounts = [AccountConfig(None, name='other')] + [AccountConfig(None, name='chosen') for _ in range(matches)]
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.setattr(checkin, 'load_accounts_config', lambda: accounts)
	monkeypatch.setattr(checkin, 'load_balance_hash', lambda: pytest.fail('Test mode must not load the balance cache'))
	monkeypatch.setattr(
		checkin.notify, 'push_message', lambda *args, **kwargs: pytest.fail('Test mode must not notify')
	)
	run = AsyncMock(return_value=CheckinResult(True))
	monkeypatch.setattr(checkin, 'check_in_account', run)

	with pytest.raises(SystemExit) as exit_info:
		await checkin.main(name)

	assert exit_info.value.code == (0 if calls else 1)
	assert run.await_count == calls
	if calls:
		assert run.call_args.args[0] is accounts[1]


@pytest.mark.parametrize(
	('index', 'expected_size', 'calls'), [(2, 3, 1), (2, 4, 0), (0, 3, 0), (4, 3, 0), (None, 3, 0)]
)
async def test_group_slot_never_runs_other_accounts(monkeypatch, index, expected_size, calls):
	accounts = [AccountConfig(None, name=name) for name in ('first', 'chosen', 'last')]
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.setattr(checkin, 'load_accounts_config', lambda: accounts)
	monkeypatch.setattr(checkin, 'load_balance_hash', lambda: None)
	monkeypatch.setattr(checkin.notify, 'push_message', lambda *args, **kwargs: pytest.fail('Unexpected notification'))
	run = AsyncMock(return_value=CheckinResult(True))
	monkeypatch.setattr(checkin, 'check_in_account', run)

	with pytest.raises(SystemExit) as exit_info:
		await checkin.main(account_index=index, expected_group_size=expected_size)

	assert exit_info.value.code == (0 if calls else 1)
	assert run.await_count == calls
	if calls:
		assert run.call_args.args[0] is accounts[1]


async def test_daily_retry_only_revisits_temporary_failures(monkeypatch):
	accounts = [AccountConfig(None, name=name) for name in ('done', 'recovering', 'blocked', 'still down')]
	calls = []
	temporary_failure = CheckinResult(False, retryable=True)
	responses = [
		iter([CheckinResult(True)]),
		iter([temporary_failure, CheckinResult(True)]),
		iter([CheckinResult(False)]),
		iter([temporary_failure, temporary_failure, temporary_failure]),
	]

	async def attempt(account, index, config):
		assert account is accounts[index]
		calls.append(index)
		return next(responses[index])

	sleep = AsyncMock()
	monkeypatch.setattr(checkin.asyncio, 'sleep', sleep)
	monkeypatch.setattr(checkin, 'check_in_account', attempt)
	results = await checkin.check_in_accounts(accounts, AppConfig({}))

	assert calls == [0, 1, 2, 3, 1, 3, 3]
	assert [results[i].success for i in range(len(accounts))] == [True, True, False, False]
	assert [call.args[0] for call in sleep.await_args_list] == [600, 600]
