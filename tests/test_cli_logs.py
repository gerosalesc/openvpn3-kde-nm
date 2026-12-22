"""Regression tests for openvpn3-kde-cli logs."""

import argparse
import subprocess
import unittest
from unittest.mock import patch

from openvpn3_kde_nm import cli


class LogsTests(unittest.TestCase):
    @patch("pathlib.Path.is_file", return_value=True)
    def test_tail_failure(self, _is_file):
        files = [str(cli.ROOT_LOG_FILE), str(cli.LOG_FILE)]
        for follow in (False, True):
            with self.subTest(follow=follow), patch.object(cli.subprocess, "run") as run:
                args = argparse.Namespace(lines=3, follow=follow)
                run.return_value = subprocess.CompletedProcess([], 1, "", "tail failed")
                self.assertEqual(cli.cmd_logs(args), 1)
                flags = ["-f"] if follow else []
                run.assert_called_once_with(["tail", "-n", "3", *flags, *files], check=False)

    @patch("pathlib.Path.is_file", return_value=True)
    @patch.object(cli.subprocess, "run", side_effect=KeyboardInterrupt)
    def test_interrupt_stops_following(self, _run, _is_file):
        self.assertEqual(cli.cmd_logs(argparse.Namespace(lines=3, follow=True)), 0)
