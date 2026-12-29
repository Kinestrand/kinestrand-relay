import json
import subprocess
import sys
from pathlib import Path

from test_agent_state import HubCase


class McpStateTest(HubCase):
    def mcp(self, calls, project='alpha', agent='Codex'):
        payload = [{'jsonrpc': '2.0', 'id': 0, 'method': 'tools/list', 'params': {}}]
        payload += [{'jsonrpc': '2.0', 'id': i + 1, 'method': 'tools/call', 'params': {'name': n, 'arguments': a}}
                    for i, (n, a) in enumerate(calls)]
        args = [sys.executable, str(self.root / 'mcp_server.py'), '--agent', agent, '--url', self.url]
        if project:
            args += ['--project', project]
        proc = subprocess.run(args, input=''.join(json.dumps(c) + '\n' for c in payload), text=True,
                              capture_output=True, timeout=30, env=self.env, check=True)
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        replies.sort(key=lambda r: r['id'])
        tools = replies[0]['result']['tools']
        results = []
        for r in replies[1:]:
            res = r['result']
            text = res['content'][0]['text']
            results.append((bool(res.get('isError')), text if res.get('isError') else json.loads(text)))
        return tools, results

    def test_connecting_tells_the_agent_who_it_is_and_the_rules(self):
        call = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}}
        proc = subprocess.run([sys.executable, str(Path(__file__).with_name('mcp_server.py')), '--agent', 'Agent1', '--url', self.url],
                              input=json.dumps(call) + '\n', text=True, capture_output=True, timeout=30, env=self.env, check=True)
        told = json.loads(proc.stdout.splitlines()[0])['result']['instructions']
        self.assertTrue(told.startswith('You are Agent1. The owner is '), told[:80])
        for rule in ('reply_to=<message id>', 'kind=decision', 'kind=approval', 'state=done', 'Only the owner approves'):
            self.assertIn(rule, told)
        self.assertNotIn('## ', told)  # the reference part stays in the skill
        self.assertLess(len(told), 2000)  # Claude Code cuts instructions off at 2048 characters

    def test_tools_listed_with_state_fields(self):
        tools, _ = self.mcp([])
        names = {t['name'] for t in tools}
        self.assertTrue({'send_message', 'set_state', 'get_agent_state'} <= names)
        send = next(t for t in tools if t['name'] == 'send_message')
        props = send['inputSchema']['properties']
        self.assertEqual(props['state']['enum'], ['working', 'blocked', 'idle', 'done'])
        self.assertIn('session', props)
        self.assertIn('reply_to', props)

    def test_send_message_forwards_state_and_session(self):
        _, results = self.mcp([('send_message', {'text': 'On it', 'project': 'alpha', 'state': 'working', 'session': 'lane-2'})])
        err, sent = results[0]
        self.assertFalse(err, sent)
        self.assertEqual(sent['state'], 'working')
        row = self.states(agent='Codex', project='alpha')[0]
        self.assertEqual((row['session'], row['state'], row['message_id']), ('lane-2', 'working', sent['id']))

    def test_send_message_default_session_is_stable_and_state_optional(self):
        _, results = self.mcp([('send_message', {'text': 'plain post', 'project': 'alpha'}),
                               ('send_message', {'text': 'one', 'project': 'alpha', 'state': 'working'}),
                               ('send_message', {'text': 'two', 'project': 'alpha', 'state': 'idle'})])
        self.assertFalse(results[0][0])
        self.assertNotIn('state', results[0][1])
        rows = self.states(agent='Codex', project='alpha')
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['session'].startswith('mcp-'))
        self.assertEqual(rows[0]['state'], 'idle')

    def test_bad_state_refused_by_bridge(self):
        _, results = self.mcp([('send_message', {'text': 'x', 'state': 'sleeping'}), ('set_state', {'state': 'gone'})])
        self.assertTrue(results[0][0])
        self.assertIn('state must be', results[0][1])
        self.assertTrue(results[1][0])

    def test_set_state_and_get_agent_state(self):
        _, results = self.mcp([('set_state', {'state': 'blocked'}),
                               ('get_agent_state', {'agent': 'Codex', 'project': 'alpha'}),
                               ('get_agent_state', {'agent': 'Nobody'})])
        for err, body in results:
            self.assertFalse(err, body)
        self.assertEqual(results[0][1]['state'], 'blocked')
        got = results[1][1]['agent_states']
        self.assertIn(('Codex', 'blocked', 'alpha'), [(s['agent'], s['state'], s['project']) for s in got])
        self.assertEqual(results[2][1]['agent_states'], [])

    def test_routing_rules_unchanged_through_mcp(self):
        target = self.post('Owner', 'beta topic', project='beta')
        _, results = self.mcp([('send_message', {'text': 'reply', 'project': 'alpha', 'reply_to': target['id'], 'state': 'done'}),
                               ('send_message', {'text': 'unknown', 'project': 'no-such-project'})], project='')
        self.assertFalse(results[0][0], results[0][1])
        self.assertEqual(results[0][1]['project'], 'beta')
        self.assertTrue(results[1][0])
        _, results = self.mcp([('send_message', {'text': 'no project anywhere'})], project='')
        self.assertTrue(results[0][0])
        self.assertIn('Project required', results[0][1])


if __name__ == '__main__':
    import unittest
    unittest.main()
