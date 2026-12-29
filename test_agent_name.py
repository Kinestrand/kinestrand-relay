import unittest

from mcp_server import resolve_agent_name


class AgentNameTest(unittest.TestCase):
    def test_claude_code_inside_desktop_app_signs_as_claude_code(self):
        self.assertEqual(resolve_agent_name('ClaudeDesktop', {'CLAUDECODE': '1'}), 'ClaudeCode')

    def test_desktop_chat_keeps_its_name(self):
        self.assertEqual(resolve_agent_name('ClaudeDesktop', {}), 'ClaudeDesktop')

    def test_other_agents_unchanged(self):
        self.assertEqual(resolve_agent_name('Codex', {'CLAUDECODE': '1'}), 'Codex')

    def test_explicit_override_wins(self):
        self.assertEqual(resolve_agent_name('ClaudeDesktop', {'KINESTRAND_RELAY_AGENT': ' Hermes ', 'CLAUDECODE': '1'}), 'Hermes')


if __name__ == '__main__':
    unittest.main()
