import unittest
from relay.scheduler import Scheduler


class GeminiCapacity(unittest.TestCase):
    def test_default_and_opt_down(self):
        self.assertEqual(Scheduler(None).capacity, {'antigravity': 4, 'claude': 1})
        for n in (1, 2, 3, 4):
            self.assertEqual(Scheduler(None, gemini_workers=n).capacity, {'antigravity': n, 'claude': 1})
        for n in (0, 5):
            with self.assertRaises(ValueError):
                Scheduler(None, gemini_workers=n)
