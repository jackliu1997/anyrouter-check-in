"""Plan one runner per configured account without reading any secrets."""

import json
import os

GROUP_SIZES = {'1': 4, '2': 4, '3': 3}


def plan_matrix(branch: str, test_group: str = '', test_account: str = '', retry_slots: str = '') -> dict:
	if test_group or test_account:
		if retry_slots or test_group not in GROUP_SIZES or not test_account.strip():
			raise ValueError('单账号试跑必须指定分组和准确的账号名，不能同时指定补跑编号')
		return {'include': [dict(group=test_group, index=0, size=GROUP_SIZES[test_group], slot=f'{test_group}-test')]}

	slots = [
		dict(group=group, index=index, size=size, slot=f'{group}-{index}')
		for group, size in GROUP_SIZES.items()
		for index in range(1, size + 1)
	]
	if retry_slots:
		requested = [slot.strip() for slot in retry_slots.split(',')]
		valid = {slot['slot'] for slot in slots}
		if len(requested) != len(set(requested)) or not set(requested) <= valid:
			raise ValueError('补跑编号必须是有效且不重复的组号-序号，例如 1-3,2-2')
		slots = [slot for slot in slots if slot['slot'] in requested]
	elif branch != 'main':
		raise ValueError('其他分支必须指定单账号试跑或补跑编号')

	return {'include': slots}


if __name__ == '__main__':
	try:
		matrix = plan_matrix(
			os.environ['GITHUB_REF_NAME'],
			os.getenv('TEST_GROUP', ''),
			os.getenv('TEST_ACCOUNT', ''),
			os.getenv('RETRY_SLOTS', ''),
		)
	except ValueError as error:
		raise SystemExit(str(error)) from error
	with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
		print(f'matrix={json.dumps(matrix, separators=(",", ":"))}', file=output)
