import json
import tempfile
import unittest
from pathlib import Path

import campaign

STATE = json.dumps({'image': 'sha256:fixture', 'verification_hash': 'v',
                    'config': {'verification': {'source': 'checks', 'command': 'true'}}})


def resume(directory, *limits, runner=None, **options):
    """campaign.resume with default run settings; the other arguments build its CampaignLimits."""
    return campaign.resume(directory, campaign.CampaignLimits(*limits, **options), runner=runner)


def finished_runner(statuses, calls=None):
    """Runner writing one result.json per attempt with the next status."""
    statuses = iter(statuses)

    def runner(record, request, artifacts):
        status = next(statuses)
        if calls is not None:
            calls.append(request)
        (Path(artifacts) / 'run').mkdir()
        (Path(artifacts) / 'run' / 'result.json').write_text(json.dumps({'status': status}))
        return {'completed': 0, 'interrupted': 130}.get(status, 1)
    return runner


class CampaignTests(unittest.TestCase):
    def test_resume_retries_and_retains_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state').write_text(STATE)
            (root / 'tasks').write_text(json.dumps(['one', 'one', 'two']))
            directory = root / 'campaign'
            campaign.create(directory, root / 'state', root / 'tasks')
            statuses = iter(['failed', 'completed', 'completed'])
            def runner(record, request, artifacts):
                result = Path(artifacts) / 'run'
                result.mkdir()
                status = next(statuses)
                (result / 'result.json').write_text(json.dumps({'status': status}))
                return 0 if status == 'completed' else 1
            self.assertEqual(resume(directory, 3, 1, 1, runner=runner), 'attempt_failed')
            self.assertEqual(resume(directory, 3, 1, 1, runner=runner), 'all_completed')
            data = json.loads((directory / 'campaign.json').read_text())
            self.assertEqual([len(t['attempts']) for t in data['tasks']], [2, 1])
            self.assertTrue((directory / data['tasks'][0]['attempts'][0]['result']).exists())

    def make(self, root, tasks):
        (root / 'state').write_text(STATE)
        (root / 'tasks').write_text(json.dumps(tasks))
        campaign.create(root / 'campaign', root / 'state', root / 'tasks')
        return root / 'campaign'

    def test_resume_retries_within_run_budget_and_reports_real_stop_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = self.make(Path(tmp), ['only'])
            reason = resume(directory, 4, 1, 1, runner=finished_runner(['failed'] * 3),
                                     max_attempts=3, continue_on_failure=True, stall_limit=5)
            data = json.loads((directory / 'campaign.json').read_text())
            self.assertEqual(len(data['tasks'][0]['attempts']), 3)
            self.assertEqual(reason, 'no_eligible_targets')
        with tempfile.TemporaryDirectory() as tmp:
            directory = self.make(Path(tmp), ['one', 'two'])
            reason = resume(directory, 1, 1, 1, runner=finished_runner(['failed']),
                                     continue_on_failure=True)
            self.assertEqual(reason, 'run_limit')

    def test_interrupted_attempt_stops_campaign_even_with_continue_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = self.make(Path(tmp), ['one', 'two'])
            runner = finished_runner(['interrupted', 'completed'])
            with self.assertRaises(KeyboardInterrupt):
                resume(directory, 5, 1, 1, runner=runner, continue_on_failure=True)
            data = json.loads((directory / 'campaign.json').read_text())
            self.assertEqual(data['stop_reason'], 'interrupted')
            self.assertEqual([len(t['attempts']) for t in data['tasks']], [1, 0])

    def test_malformed_candidate_is_recorded_as_invalid_report(self):
        for content in ('{not json', '[]', '"text"'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                directory = self.make(Path(tmp), ['one'])

                def runner(record, request, artifacts):
                    (Path(artifacts) / 'run').mkdir()
                    (Path(artifacts) / 'run' / 'result.json').write_text('{"status":"exhausted"}')
                    (Path(artifacts) / 'run' / 'candidate.json').write_text(content)
                    return 2
                self.assertEqual(resume(directory, 1, 1, 1, runner=runner), 'attempt_exhausted')
                attempt = json.loads((directory / 'campaign.json').read_text())['tasks'][0]['attempts'][0]
                self.assertEqual(attempt['status'], 'exhausted')
                self.assertEqual(attempt['report_status'], 'invalid')
                self.assertNotIn('candidate_sha256', attempt)

    def test_creation_and_limits_are_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'tasks').write_text('["one"]')
            for state in ('{}', '[]', json.dumps({'image': 'x', 'config': {}, 'verification_hash': 'v'})):
                (root / 'state').write_text(state)
                with self.subTest(state=state), self.assertRaises(ValueError):
                    campaign.create(root / 'campaign', root / 'state', root / 'tasks')
                self.assertFalse((root / 'campaign').exists())
            directory = self.make(root, ['one'])
            unused = finished_runner([])
            for kwargs in ({'stall_limit': 1}, {'stall_limit': 1.5}, {'max_attempts': True}):
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    resume(directory, 1, 1, 1, runner=unused, **kwargs)
            with self.assertRaises(ValueError):
                resume(directory, 1.0, 1, 1, runner=unused)
            for kwargs in ({'budget': '90'}, {'budget': None, 'run_timeout': None}):
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    campaign.CampaignLimits(**dict({'max_runs': 1, 'run_timeout': 1, 'steps': 1}, **kwargs))
            with self.assertRaises(ValueError):
                campaign.Reproducer('true', '15')

    def test_command_timeout_is_forwarded_to_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = self.make(Path(tmp), ['one'])
            calls = []
            campaign.resume(directory, campaign.CampaignLimits(1, 1, 1), campaign.RunSettings(command_timeout=90),
                            finished_runner(['completed'], calls))
            self.assertEqual(calls[0].command_timeout, 90)

    def test_unknown_or_malformed_campaign_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = self.make(Path(tmp), ['only'])
            good = json.loads((directory / 'campaign.json').read_text())
            target = good['tasks'][0]
            def attempts(*entries):
                return dict(good, tasks=[dict(target, attempts=list(entries))])
            bad = [dict(good, version=3), dict(good, version='2'), dict(good, version=True),
                   {k: v for k, v in good.items() if k != 'prepared_sha256'},
                   dict(good, tasks={}), dict(good, tasks=[]), attempts({}),
                   attempts({'status': 'failed', 'commands': '3'}), attempts({'status': 'failed', 'commands': True}),
                   attempts({'status': 'skipped'}), attempts({'status': 'failed', 'finding_ids': [{}]}), []]
            for data in bad:
                campaign.save(directory / 'campaign.json', data)
                for call in (lambda: campaign.status(directory),
                             lambda: resume(directory, 1, 1, 1, runner=finished_runner(['completed']))):
                    with self.subTest(data=data), self.assertRaises(ValueError):
                        call()
            legacy = {k: v for k, v in good.items() if k not in ('version', 'prepared_sha256')}
            campaign.save(directory / 'campaign.json', legacy)
            self.assertEqual(campaign.status(directory)['campaign']['tasks'][0]['task'], 'only')

    def test_proposals_are_checked_and_stay_inside_runs(self):
        from test_investigation import finding_report, report_bundle
        with tempfile.TemporaryDirectory() as tmp:
            directory = self.make(Path(tmp), ['only'])
            data = json.loads((directory / 'campaign.json').read_text())
            (directory / 'runs' / '0' / 'a').mkdir(parents=True)
            report = campaign.import_report(report_bundle(finding_report()), 'runs/0/a/candidate.json')
            proposal = report['findings'][0]
            reports = {'outside': ('../proposals.json', {'findings': [proposal]}),
                       'not an object': ('runs/0/a/proposals.json', [proposal]),
                       'no location': ('runs/0/a/proposals.json',
                                       {'findings': [{k: v for k, v in proposal.items() if k != 'location'}]})}
            for name, (relative, report) in reports.items():
                (directory / relative).write_text(json.dumps(report))
                data['tasks'][0]['attempts'] = [{'status': 'failed', 'proposals': relative}]
                campaign.save(directory / 'campaign.json', data)
                for call in (lambda: campaign.status(directory),
                             lambda: campaign.review(directory, campaign.ProposalRef(0, 0, 0), 'rejected')):
                    with self.subTest(name), self.assertRaises(ValueError):
                        call()

    def test_lock_contention_names_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = self.make(Path(tmp), ['only'])
            with campaign.locked(directory):
                for call in (lambda: resume(directory, 1, 1, 1, runner=finished_runner(['completed'])),
                             lambda: campaign.review(directory, campaign.ProposalRef(0, 0, 0), 'rejected')):
                    with self.assertRaises(ValueError) as caught:
                        call()
                    self.assertIn(str(directory / '.lock'), str(caught.exception))

    def test_malformed_findings_ledger_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'runs').mkdir()
            (root / 'runs' / 'events.jsonl').write_text('evidence')
            finding = {'title': 'Issue', 'location': 'a.c:1', 'root_cause': 'overflow',
                       'status': 'suspected', 'evidence': ['runs/events.jsonl']}
            extra = [{'id': 'x', 'identity': ['a.c:1', 'overflow', 'extra'], 'observations': []}]
            for ledger in ('{}', '[{"id": "x"}]', '[1]', json.dumps(extra)):
                (root / 'findings.json').write_text(ledger)
                with self.subTest(ledger=ledger), self.assertRaises(ValueError):
                    campaign.record_finding(root, finding)

    def test_findings_retain_observations_and_reject_external_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'runs' / '0').mkdir(parents=True)
            (root / 'runs' / '0' / 'events.jsonl').write_text('evidence')
            finding = {'title': 'Issue', 'location': 'src/a.c:1', 'root_cause': 'overflow',
                       'status': 'suspected', 'evidence': ['runs/0/events.jsonl']}
            first = campaign.record_finding(root, finding)
            finding['status'] = 'confirmed'
            self.assertEqual(first, campaign.record_finding(root, finding))
            data = json.loads((root / 'findings.json').read_text())
            self.assertEqual(len(data[0]['observations']), 2)
            finding['evidence'] = ['../outside']
            with self.assertRaises(ValueError):
                campaign.record_finding(root, finding)

    def test_replay_uses_distinct_workers_and_records_both_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'prepared.json').write_text(STATE)
            run = root / 'runs' / '0' / 'attempt' / 'run'
            run.mkdir(parents=True)
            for name in ('original', 'candidate', 'result'):
                (run / (name + '.json')).write_text('{}')
            campaign.save(root / 'campaign.json', {'tasks': [{'task': 'one', 'attempts': [
                {'status': 'failed', 'result': 'runs/0/attempt/run/result.json'}]}]})
            workers = []
            class FakeWorker:
                def __init__(self, *args, **kwargs):
                    workers.append(self)
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    pass
                def restore(self, bundle):
                    self.bundle = bundle
                def execute(self, command, timeout):
                    return (1 if len(workers) == 1 else 0), 'diagnostic'
            path = campaign.replay(root, 'runs/0/attempt/run', campaign.Reproducer('test command'), worker_class=FakeWorker)
            report = json.loads((root / path / 'replay.json').read_text())
            self.assertEqual(report['status'], 'failure_then_pass')
            self.assertEqual(len(workers), 2)
            self.assertIn('snapshot_sha256', report['results']['original'])
            with self.assertRaises(ValueError):
                campaign.replay(root, '../outside', campaign.Reproducer('test'), worker_class=FakeWorker)

    def test_attempt_limit_prevents_unbounded_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state').write_text(STATE)
            (root / 'tasks').write_text('["one"]')
            campaign.create(root / 'campaign', root / 'state', root / 'tasks')
            calls = []
            def runner(*args, **kwargs):
                calls.append(True)
                return 1
            for _ in range(4):
                resume(root / 'campaign', 1, 1, 1, runner=runner, max_attempts=2)
            self.assertEqual(len(calls), 2)
            data = json.loads((root / 'campaign' / 'campaign.json').read_text())
            self.assertEqual(data['stop_reason'], 'no_eligible_targets')

    def test_scheduler_tracks_proposals_and_stalls_without_starving_new_targets(self):
        from test_investigation import finding_report, report_bundle
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state').write_text(STATE)
            (root / 'tasks').write_text(json.dumps([
                {'task': 'parser', 'scope': 'parse.c', 'priority': 9},
                {'task': 'decoder', 'scope': 'decode.c'}]))
            directory = root / 'campaign'
            campaign.create(directory, root / 'state', root / 'tasks')
            prompts = []
            def runner(record, request, artifacts):
                prompts.append(request.task)
                run = Path(artifacts) / 'run'
                run.mkdir()
                (run / 'result.json').write_text('{"status":"exhausted"}')
                (run / 'candidate.json').write_text(json.dumps(report_bundle(finding_report())))
                return 2
            resume(directory, 1, 1, 1, runner=runner)
            resume(directory, 1, 1, 1, runner=runner)
            self.assertTrue(prompts[0].startswith('parser'))
            self.assertTrue(prompts[1].startswith('decoder'))
            resume(directory, 2, 1, 1, runner=runner, continue_on_failure=True)
            state = campaign.status(directory)
            self.assertTrue(all(t['stalled'] and t['attempted_at'] for t in state['campaign']['tasks']))
            self.assertEqual(len(state['proposed_findings']), 1)
            self.assertFalse((directory / 'findings.json').exists())
            campaign.review(directory, campaign.ProposalRef(0, 0, 0), 'rejected')
            ledger = json.loads((directory / 'findings.json').read_text())
            self.assertEqual(ledger[0]['observations'][0]['status'], 'rejected')

    def run_attempts(self, attempts, stall_limit=2):
        """Run one target through attempts of (result fields, report); return the target."""
        from test_investigation import report_bundle
        attempts = iter(attempts)

        def runner(record, request, artifacts):
            result, report = next(attempts)
            run = Path(artifacts) / 'run'
            run.mkdir()
            (run / 'result.json').write_text(json.dumps(dict({'status': 'exhausted'}, **result)))
            (run / 'candidate.json').write_text(json.dumps(report_bundle(report)))
            return 2
        with tempfile.TemporaryDirectory() as tmp:
            directory = self.make(Path(tmp), ['only'])
            resume(directory, 5, 1, 1, runner=runner, max_attempts=5,
                            continue_on_failure=True, stall_limit=stall_limit)
            return json.loads((directory / 'campaign.json').read_text())['tasks'][0]

    def test_attempts_without_commands_do_not_count_toward_stalls(self):
        from test_investigation import finding_report
        outage = ({'commands': 0, 'error': 'endpoint refused'}, finding_report())
        worked = ({'commands': 4}, finding_report())
        target = self.run_attempts([outage, outage, outage, worked, worked])
        self.assertEqual(len(target['attempts']), 5)
        self.assertTrue(target['stalled'])
        self.assertEqual([a['commands'] for a in target['attempts']], [0, 0, 0, 4, 4])

    def test_malformed_result_fields_are_not_copied(self):
        from test_investigation import finding_report
        bad = ({'commands': True, 'stop_reason': ['repeated_command']}, finding_report())
        target = self.run_attempts([bad, bad])
        self.assertTrue(all('commands' not in a and 'stop_reason' not in a for a in target['attempts']))
        self.assertTrue(target['stalled'])  # unchanged candidates still count

    def test_new_findings_count_as_progress_without_file_changes(self):
        from test_investigation import finding_report
        reports = []
        for index in range(3):
            report = finding_report()
            report['findings'][0]['location'] = f'parse.c:decode{index}'
            reports.append(({'commands': 3}, report))
        target = self.run_attempts(reports + [reports[-1]])
        self.assertEqual(len(target['attempts']), 4)
        self.assertTrue(target['stalled'])

    def test_one_repeated_command_run_does_not_stall_the_target(self):
        from test_investigation import finding_report
        def attempt(index, stop_reason=None):
            report = finding_report()
            report['findings'][0]['location'] = f'parse.c:decode{index}'  # never unchanged
            return dict({'commands': 3}, **({'stop_reason': stop_reason} if stop_reason else {})), report
        target = self.run_attempts([attempt(0, 'repeated_command'), attempt(1),
                                    attempt(2, 'repeated_command'), attempt(3, 'repeated_command')])
        self.assertEqual(len(target['attempts']), 4)
        self.assertTrue(target['stalled'])
        self.assertIn('No progress', target['attempts'][-1]['reason'])

    def test_status_reports_finding_index_used_by_review(self):
        from test_investigation import finding_report, report_bundle
        report = finding_report()
        second = dict(report['findings'][0], title='Leak', location='decode.c:free', root_cause='double free')
        report['findings'].append(second)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state').write_text(STATE)
            (root / 'tasks').write_text(json.dumps(['decoder']))
            directory = root / 'campaign'
            campaign.create(directory, root / 'state', root / 'tasks')

            def runner(record, request, artifacts):
                run = Path(artifacts) / 'run'
                run.mkdir()
                (run / 'result.json').write_text('{"status":"exhausted"}')
                (run / 'candidate.json').write_text(json.dumps(report_bundle(report)))
                return 2
            resume(directory, 1, 1, 1, runner=runner)
            groups = campaign.status(directory)['proposed_findings'].values()
            leak = next(g for g in groups if g['title'] == 'Leak')['observations'][0]
            self.assertEqual((leak['target'], leak['attempt'], leak['finding']), (0, 0, 1))
            campaign.review(directory, campaign.ProposalRef(leak['target'], leak['attempt'], leak['finding']), 'rejected')
            ledger = json.loads((directory / 'findings.json').read_text())
            self.assertEqual(ledger[0]['observations'][0]['title'], 'Leak')

    def test_state_identity_and_finite_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state').write_text(STATE)
            (root / 'tasks').write_text('["target"]')
            directory = root / 'campaign'
            campaign.create(directory, root / 'state', root / 'tasks')
            with self.assertRaises(ValueError):
                resume(directory, 1, 1, 1, budget=float('nan'))
            (directory / 'prepared.json').write_text('{"changed":true}')
            with self.assertRaises(ValueError):
                resume(directory, 1, 1, 1)

    def test_deadline_stops_selection_and_interruption_is_durable(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state').write_text(STATE)
            (root / 'tasks').write_text('["one", "two"]')
            directory = root / 'campaign'
            campaign.create(directory, root / 'state', root / 'tasks')
            calls = []
            def runner(record, request, artifacts):
                calls.append(request.timeout)
                raise KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                resume(directory, 1, 10, 2, runner=runner, budget=3)
            data = json.loads((directory / 'campaign.json').read_text())
            self.assertEqual(data['stop_reason'], 'interrupted')
            self.assertEqual(data['tasks'][0]['attempts'][0]['status'], 'interrupted')
            self.assertLessEqual(calls[0], 3)
            with patch('campaign.time.monotonic', side_effect=[0, 2]):
                reason = resume(directory, 2, 10, 2, runner=runner, budget=1)
            self.assertEqual(reason, 'time_budget')
            self.assertEqual(len(calls), 1)
