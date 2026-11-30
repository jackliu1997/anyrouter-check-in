"""Use AnyRouter's current sign-in form and profile check-in button."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from playwright.async_api import Error, Page, Response, async_playwright

DOMAIN = 'https://anyrouter.top'
CHECKIN_PATH = '/api/user/checkin'
SIGN_IN_BUTTON = re.compile(r'^(登录|登入|登錄|Sign in|Log in)$', re.I)
CHECKIN_BUTTON = re.compile(r'^(立即签到|立即簽到|Check in now)$', re.I)
CHECKED_IN_BUTTON = re.compile(r'^(已签到|已簽到|Checked in)$', re.I)

CheckinResult = tuple[bool, dict | None, dict | None]


def _matches_response(response: Response, url: str, method: str) -> bool:
	return response.request.method == method and urlsplit(response.url)[:3] == urlsplit(url)[:3]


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
	user_url = f'{domain}/api/user/self'
	checkin_url = f'{domain}{CHECKIN_PATH}'
	before = None
	stage = 'opening the sign-in form'
	try:
		# The protected page sends a fresh session to sign-in with a return URL.
		await page.goto(profile_url, wait_until='domcontentloaded')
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
		status = await _success_data(await status_response.value)
		if not before or not before.get('id'):
			print('[FAILED] AnyRouter: No authenticated user profile')
			return False, None, None
		if not status or status.get('enabled') is not True:
			print('[FAILED] AnyRouter: Check-in is unavailable for this session')
			return False, before, None
		stats = status.get('stats')
		checked_today = stats.get('checked_in_today') if isinstance(stats, dict) else None
		if checked_today is True:
			print('[SUCCESS] AnyRouter: Already checked in today')
			return True, before, before
		if checked_today is not False:
			print("[FAILED] AnyRouter: Could not determine today's check-in status")
			return False, before, None

		stage = 'submitting check-in'
		async with page.expect_response(lambda r: _matches_response(r, checkin_url, 'POST')) as checkin_response:
			await page.get_by_role('button', name=CHECKIN_BUTTON).click()
		response = await checkin_response.value
		if await _success_data(response) is None:
			print(f'[FAILED] AnyRouter: Check-in rejected (HTTP {response.status}); check the site in your browser')
			return False, before, None

		stage = "confirming today's check-in in the profile"
		await page.get_by_role('button', name=CHECKED_IN_BUTTON).wait_for(state='visible')
	except Error as error:
		print(f'[FAILED] AnyRouter: Stopped while {stage} ({type(error).__name__})')
		return False, before, None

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
	return True, before, after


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
		return False, None, None
