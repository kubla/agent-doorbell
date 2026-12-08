import io
import unittest
from contextlib import redirect_stdout

from agent_doorbell.cli import main


class CLITest(unittest.TestCase):
    def test_version(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as exit_context:
            main(["--version"])

        self.assertEqual(exit_context.exception.code, 0)
        self.assertEqual(output.getvalue(), "doorbell 0.1.0\n")
