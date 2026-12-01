"""The CLI parser's consistency surface: the --text alias and help text."""

from __future__ import annotations

import argparse
import contextlib
import io
import unittest

from helm import cli

TEXT_COMMANDS = (
    ["route", "demo"],
    ["project", "note", "demo"],
    ["project", "action", "demo"],
)


def subparser(parser: argparse.ArgumentParser, *path: str) -> argparse.ArgumentParser:
    for name in path:
        action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        parser = action.choices[name]
    return parser


class TextAliasTests(unittest.TestCase):
    def parse(self, argv: list[str]) -> argparse.Namespace:
        return cli._build_parser().parse_args(argv)

    def test_positional_and_option_spellings_parse_the_same(self) -> None:
        for prefix in TEXT_COMMANDS:
            with self.subTest(command=" ".join(prefix[:-1])):
                positional = self.parse([*prefix, "ship the fix"])
                option = self.parse([*prefix, "--text", "ship the fix"])
                self.assertEqual(positional.text, "ship the fix")
                self.assertEqual(vars(positional), vars(option))
                self.assertFalse(hasattr(option, "text_option"))

    def test_text_is_required_and_given_once(self) -> None:
        for prefix in TEXT_COMMANDS:
            for argv in (prefix, [*prefix, "one", "--text", "two"]):
                with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as exit_:
                        self.parse(argv)
                    self.assertEqual(exit_.exception.code, 2)


class HelpTextTests(unittest.TestCase):
    def test_core_task_and_worker_commands_describe_themselves(self) -> None:
        parser = cli._build_parser()
        for group, names in (
            ("task", ("create", "approve", "merge", "allocate", "inspect")),
            ("worker", ("launch", "poll", "wait")),
        ):
            action = next(
                a for a in subparser(parser, group)._actions
                if isinstance(a, argparse._SubParsersAction)
            )
            helps = {choice.dest: choice.help for choice in action._choices_actions}
            for name in names:
                with self.subTest(command=f"{group} {name}"):
                    self.assertTrue(helps.get(name))
        merge_help = next(
            c.help for c in next(
                a for a in subparser(parser, "task")._actions
                if isinstance(a, argparse._SubParsersAction)
            )._choices_actions if c.dest == "merge"
        )
        self.assertIn("task approve", merge_help)


if __name__ == "__main__":
    unittest.main()
