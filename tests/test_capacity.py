import unittest
from relay.scheduler import Scheduler


class GeminiCapacity(unittest.TestCase):
    def test_default_and_opt_down(self):
        self.assertEqual(Scheduler(None).capacity, {'antigravity': 0, 'claude': 0})
        for n in (0, 1, 4, 5, 21):
            self.assertEqual(Scheduler(None, gemini_workers=n, claude_workers=n).capacity,
                             {'antigravity': n, 'claude': n})
        for flag in ('gemini_workers', 'claude_workers'):
            for invalid in (-1, True, 1.5):
                with self.assertRaises(ValueError):
                    Scheduler(None, **{flag: invalid})
