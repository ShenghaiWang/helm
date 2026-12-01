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

    def test_options_may_sit_between_project_and_text(self) -> None:
        for argv in (
            ["route", "p", "--ticket", "T-1", "hello"],
            ["project", "note", "p", "--supersedes", "x", "hello"],
            ["project", "action", "p", "--source", "s", "hello"],
            ["project", "action", "p", "--task", "t-1", "--source", "s", "hello"],
        ):
            with self.subTest(argv=argv):
                parsed = self.parse(argv)
                self.assertEqual((parsed.project_id, parsed.text), ("p", "hello"))

    def test_text_option_may_follow_other_options(self) -> None:
        parsed = self.parse(["route", "p", "--ticket", "T-1", "--text", "hello"])
        self.assertEqual((parsed.project_id, parsed.text, parsed.ticket), ("p", "hello", "T-1"))

    def test_every_pre_alias_shape_parses_as_the_pre_alias_parser_did(self) -> None:
        """The parser before the alias, rebuilt: text was a required positional."""
        old = argparse.ArgumentParser(prog="helm")
        old_commands = old.add_subparsers(dest="command", required=True)
        route = old_commands.add_parser("route")
        route.add_argument("project_id")
        route.add_argument("text")
        for flag in ("--agent", "--model", "--ticket"):
            route.add_argument(flag)
        route.add_argument("--command", dest="worker_command_text")
        route.add_argument("--no-herdr", dest="herdr", action="store_false", default=True)
        route.add_argument("--new", dest="new_lead", action="store_true", default=False)
        project = old_commands.add_parser("project").add_subparsers(dest="project_command")
        note = project.add_parser("note")
        note.add_argument("project_id")
        note.add_argument("text")
        note.add_argument("--supersedes", default="")
        action = project.add_parser("action")
        action.add_argument("project_id")
        action.add_argument("text")
        action.add_argument("--source", default="helm")
        action.add_argument("--task", dest="task_id")
        for argv in (
            ["route", "p", "hello", "--ticket", "T"],
            ["route", "--ticket", "T", "p", "hello"],
            ["route", "p", "--ticket", "T", "hello"],
            ["route", "--new", "p", "--no-herdr", "hello", "--model", "m"],
            ["project", "note", "p", "--supersedes", "x", "hello"],
            ["project", "note", "--supersedes", "x", "p", "hello"],
            ["project", "action", "p", "--source", "s", "hello", "--task", "t"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(vars(self.parse(argv)), vars(old.parse_args(argv)) | {
                    "state_dir": None, "helm_root": None,
                })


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
