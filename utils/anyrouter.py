"""Use AnyRouter's current sign-in form and profile check-in button."""

from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import urlsplit

from playwright.async_api import Error, Page, Response, TimeoutError, async_playwright

DOMAIN = 'https://anyrouter.top'
CHECKIN_PATH = '/api/user/checkin'
SIGN_IN_BUTTON = re.compile(r'^(登录|登入|登錄|Sign in|Log in)$', re.I)
CHECKIN_BUTTON = re.compile(r'^(立即签到|立即簽到|Check in now)$', re.I)
CHECKED_IN_BUTTON = re.compile(r'^(已签到|已簽到|Checked in)$', re.I)


class CheckinResult(NamedTuple):
	success: bool
	before: dict | None = None
	after: dict | None = None
	retryable: bool = False


def _matches_response(response: Response, url: str, method: str) -> bool:
	return response.request.method == method and urlsplit(response.url)[:3] == urlsplit(url)[:3]


def _can_retry_http(response: Response | None) -> bool:
	return (
		response is not None
		and response.status in {408, 500, 502, 503, 504}
		and response.headers.get('cf-mitigated') != 'challenge'
	)


async def _success_data(response: Response) -> dict | None:
	if not response.ok:
		return None
	try:
		payload = await response.json()
	except ValueError:
		return None
	if isinstance(payload, dict) and payload.get('success') is True:
		data = payload.get('data')
		if isinstance(data, dict):
			return data
	return None


async def check_in_on_page(page: Page, domain: str, email: str, password: str, timeout_ms: int) -> CheckinResult:
	"""Keep sign-in, check-in, and verification inside the same browser session."""
	page.set_default_timeout(timeout_ms)
	profile_url = f'{domain}/profile'
	login_url = f'{domain}/api/user/login'
	user_url = f'{domain}/api/user/self'
	checkin_url = f'{domain}{CHECKIN_PATH}'
	before = None
	stage = 'opening the profile'
	login_response = None

	def remember_login_response(response: Response) -> None:
		nonlocal login_response
		if _matches_response(response, login_url, 'POST'):
			login_response = response

	page.on('response', remember_login_response)
	try:
		# The protected page sends a fresh session to sign-in with a return URL.
		opening = await page.goto(profile_url, wait_until='domcontentloaded')
		if opening is not None and not opening.ok:
			print(f'[FAILED] AnyRouter: Could not open profile (HTTP {opening.status})')
			return CheckinResult(False, retryable=_can_retry_http(opening))
		stage = 'opening the sign-in form'
		await page.wait_for_url(
			lambda url: urlsplit(url)[:3] == urlsplit(f'{domain}/sign-in')[:3],
			wait_until='domcontentloaded',
		)
		form = page.locator('form').filter(has=page.locator('input[name="username"]'))
		await form.locator('input[name="username"]').fill(email)
		await form.locator('input[name="password"][type="password"]').fill(password)

		stage = 'verifying login and reading initial check-in status'
		async with (
			page.expect_response(lambda r: _matches_response(r, user_url, 'GET') and r.ok) as user_response,
			page.expect_response(lambda r: _matches_response(r, checkin_url, 'GET')) as status_response,
		):
			await form.get_by_role('button', name=SIGN_IN_BUTTON).click()
			await page.wait_for_url(
				lambda url: urlsplit(url)[:2] == urlsplit(profile_url)[:2]
				and urlsplit(url).path.rstrip('/') == '/profile',
				wait_until='domcontentloaded',
			)
		before = await _success_data(await user_response.value)
		status_http = await status_response.value
		status = await _success_data(status_http)
		if not before or not before.get('id'):
			print('[FAILED] AnyRouter: No authenticated user profile')
			return CheckinResult(False)
		if not status or status.get('enabled') is not True:
			print('[FAILED] AnyRouter: Check-in is unavailable for this session')
			return CheckinResult(False, before, retryable=_can_retry_http(status_http))
		stats = status.get('stats')
		checked_today = stats.get('checked_in_today') if isinstance(stats, dict) else None
		if checked_today is True:
			print('[SUCCESS] AnyRouter: Already checked in today')
			return CheckinResult(True, before, before)
		if checked_today is not False:
			print("[FAILED] AnyRouter: Could not determine today's check-in status")
			return CheckinResult(False, before)

		stage = 'submitting check-in'
		async with page.expect_response(lambda r: _matches_response(r, checkin_url, 'POST')) as checkin_response:
			await page.get_by_role('button', name=CHECKIN_BUTTON).click()
		response = await checkin_response.value
		if await _success_data(response) is None:
			print(f'[FAILED] AnyRouter: Check-in rejected (HTTP {response.status}); check the site in your browser')
			return CheckinResult(False, before, retryable=_can_retry_http(response))

		stage = "confirming today's check-in in the profile"
		await page.get_by_role('button', name=CHECKED_IN_BUTTON).wait_for(state='visible')
	except Error as error:
		print(f'[FAILED] AnyRouter: Stopped while {stage} ({type(error).__name__})')
		retryable = (
			stage == 'opening the profile'
			and isinstance(error, TimeoutError)
			or stage == 'verifying login and reading initial check-in status'
			and _can_retry_http(login_response)
			or stage == "confirming today's check-in in the profile"
			and isinstance(error, TimeoutError)
		)
		return CheckinResult(False, before, retryable=retryable)
	finally:
		page.remove_listener('response', remember_login_response)

	print('[SUCCESS] AnyRouter: Check-in confirmed in the profile')
	# Check-in is confirmed. A later failure to refresh the balance should not undo that result.
	after = None
	try:
		async with page.expect_response(
			lambda r: _matches_response(r, user_url, 'GET') and r.ok, timeout=min(timeout_ms, 15_000)
		) as balance_response:
			await page.reload(wait_until='domcontentloaded', timeout=min(timeout_ms, 15_000))
		after = await _success_data(await balance_response.value)
	except Error:
		print('[WARN] AnyRouter: Could not refresh balance after check-in')
	return CheckinResult(True, before, after)


async def check_in_with_browser(email: str, password: str, *, headless: bool, timeout_ms: int) -> CheckinResult:
	try:
		async with async_playwright() as playwright:
			browser = await playwright.chromium.launch(headless=headless)
			try:
				page = await browser.new_page(locale='zh-CN')
				return await check_in_on_page(page, DOMAIN, email, password, timeout_ms)
			finally:
				await browser.close()
	except Error as error:
		print(f'[FAILED] AnyRouter: Could not run the browser ({type(error).__name__})')
		return CheckinResult(False)
