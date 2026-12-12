import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).parents[2] / "config" / "scripts"
HOOK = SCRIPTS / "resurrect-command-hook"
WRAPPER = SCRIPTS / "claude-then-shell"


def rewrite(command: str) -> str:
    """Run the hook as Zellij does: sh -c with RESURRECT_COMMAND set."""
    environment = dict(os.environ, RESURRECT_COMMAND=command)
    finished = subprocess.run(
        ["sh", "-c", f'"{HOOK}"'],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    return finished.stdout


class ResurrectCommandHookTests(unittest.TestCase):
    def test_claude_is_resurrected_through_the_wrapper(self):
        self.assertEqual(rewrite("claude -r"), f"{WRAPPER} -r")

    def test_claude_without_arguments_keeps_no_arguments(self):
        self.assertEqual(rewrite("claude"), str(WRAPPER))

    def test_claude_given_by_path_is_resurrected_through_the_wrapper(self):
        self.assertEqual(
            rewrite("/home/serg/.local/bin/claude --resume abc"),
            f"{WRAPPER} --resume abc",
        )

    def test_a_running_wrapper_seen_through_its_interpreter_is_kept_as_the_wrapper(self):
        self.assertEqual(rewrite(f"bash {WRAPPER} -r"), f"{WRAPPER} -r")

    def test_extra_whitespace_between_words_does_not_hide_the_wrapper(self):
        self.assertEqual(rewrite(f"bash  {WRAPPER}   -r"), f"{WRAPPER} -r")
        self.assertEqual(rewrite("claude  --resume   abc"), f"{WRAPPER} --resume abc")

    def test_the_wrapper_itself_is_kept(self):
        self.assertEqual(rewrite(f"{WRAPPER} -r"), f"{WRAPPER} -r")

    def test_other_commands_pass_through_unchanged(self):
        for command in ["htop", "vim /tmp/claude notes", "bash -i", "claudette -x", "bash /tmp/other -r"]:
            with self.subTest(command=command):
                self.assertEqual(rewrite(command), command)


class ClaudeThenShellTests(unittest.TestCase):
    def test_runs_claude_with_its_arguments_then_becomes_the_shell(self):
        with tempfile.TemporaryDirectory() as scratch:
            bin_dir = Path(scratch)
            record = bin_dir / "record"
            fake_claude = bin_dir / "claude"
            fake_claude.write_text(f'#!/bin/sh\nprintf "claude %s\\n" "$*" >> "{record}"\n')
            fake_claude.chmod(0o755)
            fake_shell = bin_dir / "fake-shell"
            fake_shell.write_text(f'#!/bin/sh\nprintf "shell %s\\n" "$$" >> "{record}"\n')
            fake_shell.chmod(0o755)
            environment = dict(
                os.environ,
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                SHELL=str(fake_shell),
            )

            finished = subprocess.run(
                [str(WRAPPER), "--resume", "abc"],
                env=environment,
                capture_output=True,
                text=True,
            )

            self.assertEqual(finished.returncode, 0)
            lines = record.read_text().splitlines()
            self.assertEqual(lines[0], "claude --resume abc")
            self.assertTrue(lines[1].startswith("shell "))


if __name__ == "__main__":
    unittest.main()
