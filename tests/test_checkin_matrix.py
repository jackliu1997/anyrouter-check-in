import pytest

from scripts.checkin_matrix import plan_matrix


def test_main_plans_one_task_per_account():
	slots = plan_matrix('main')['include']
	assert [job['slot'] for job in slots] == [
		'1-1',
		'1-2',
		'1-3',
		'1-4',
		'2-1',
		'2-2',
		'2-3',
		'2-4',
		'3-1',
		'3-2',
		'3-3',
	]
	assert all(job['slot'] == f'{job["group"]}-{job["index"]}' and 1 <= job['index'] <= job['size'] for job in slots)


def test_named_trial_and_focused_retry_on_branch():
	assert [job['slot'] for job in plan_matrix('fix/test', test_group='3', test_account='chosen')['include']] == [
		'3-test'
	]
	assert [job['slot'] for job in plan_matrix('fix/test', retry_slots='1-3,1-4,2-2,2-3')['include']] == [
		'1-3',
		'1-4',
		'2-2',
		'2-3',
	]


@pytest.mark.parametrize(
	('branch', 'params'),
	[
		('fix/test', {}),
		('main', {'test_group': '2'}),
		('main', {'retry_slots': '3-4'}),
		('main', {'retry_slots': '1-3,1-3'}),
		('main', {'retry_slots': '1-3,', 'test_group': '2', 'test_account': 'chosen'}),
	],
)
def test_invalid_inputs_never_fall_back_to_full_run(branch, params):
	with pytest.raises(ValueError):
		plan_matrix(branch, **params)
