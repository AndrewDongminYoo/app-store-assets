import contextlib
import io
import json
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from offline_support import ROOT, fixture, module, write_json


class OfflineCLITests(unittest.TestCase):
    def setUp(self):
        self.root, self.profile = fixture(self)
        self.cli = module("cli")

    def call(self, command, *extra, prefix=()):
        out = io.StringIO()
        err = io.StringIO()
        actual = subprocess.run

        def local_only(argv, *a, **k):
            if not isinstance(argv, list) or Path(argv[0]).name not in (
                "git",
                "magick",
            ):
                raise AssertionError("forbidden subprocess")
            return actual(argv, *a, **k)

        with (
            patch.object(
                socket.socket,
                "connect",
                side_effect=AssertionError("network forbidden"),
            ),
            patch.object(subprocess, "run", side_effect=local_only),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = self.cli.main(
                [
                    *prefix,
                    command,
                    "--root",
                    str(self.root),
                    "--target",
                    "production",
                    *extra,
                ]
            )
        return (code, out.getvalue(), err.getvalue())

    def test_doctor_and_plan_create_no_outputs_and_report_local_scope(self):
        before = set(self.root.rglob("*"))
        for argv in (("doctor",), ("plan", "--operation", "metadata")):
            code, out, err = self.call(*argv)
            self.assertEqual(code, 0, err)
            self.assertEqual(err, "")
            result = json.loads(out)
            result = result.get("payload", result)
            self.assertEqual(result["effects"], [])
            self.assertIs(result["remote_verified"], False)
        self.assertEqual(set(self.root.rglob("*")), before)

    def test_diff_reports_metadata_changes_as_json(self):
        before = "metadata/listing.json"
        after = "metadata/updated.json"
        updated = json.loads((self.root / before).read_text())
        updated["fields"]["en-US"]["description"] = "Updated description"
        write_json(self.root / after, updated)

        code, out, err = self.call("diff", "--before", before, "--after", after)

        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(
            json.loads(out),
            [
                {
                    "path": "fields.en-US.description",
                    "kind": "change",
                    "before": "Approved description",
                    "after": "Updated description",
                }
            ],
        )

    def test_legacy_options_can_precede_command(self):
        listing = "metadata/listing.json"
        write_json(self.root / "plan", self.profile)
        code, out, err = self.call(
            "diff",
            "--after",
            listing,
            prefix=("--profile", "plan", f"--before={listing}"),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out), [])

    def test_invalid_command_arguments_fail_before_project_access(self):
        before = ("--before", "before.json")
        after = ("--after", "after.json")
        cases = (
            ("diff", (), ("required", "--before", "--after")),
            ("diff", before, ("required", "--after")),
            ("diff", after, ("required", "--before")),
            ("diff", (*before, "--after", ""), ("--after", "non-empty path")),
            (
                "doctor",
                ("--operation", "metadata"),
                ("unrecognized arguments", "--operation"),
            ),
            ("doctor", before, ("unrecognized arguments", "--before")),
            ("doctor", ("--dry-run",), ("unrecognized arguments", "--dry-run")),
            ("plan", after, ("unrecognized arguments", "--after")),
            (
                "diff",
                (*before, *after, "--operation", "images"),
                ("unrecognized arguments", "--operation"),
            ),
            (
                "diff",
                (*before, *after, "--dry-run"),
                ("unrecognized arguments", "--dry-run"),
            ),
        )
        with patch.object(
            self.cli, "local_context", side_effect=AssertionError("project touched")
        ):
            for command, flags, diagnostics in cases:
                with self.subTest(command=command, flags=flags):
                    out = io.StringIO()
                    err = io.StringIO()
                    with (
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(err),
                        self.assertRaises(SystemExit) as error,
                    ):
                        self.cli.main([command, "--target", "ios", *flags])
                    self.assertEqual(error.exception.code, 2)
                    self.assertEqual(out.getvalue(), "")
                    self.assertIn("usage:", err.getvalue())
                    for diagnostic in diagnostics:
                        self.assertIn(diagnostic, err.getvalue())

    def test_command_help_shows_invocation(self):
        for command, flags, example in (
            ("doctor", ("--target TARGET",), "--target ios-production"),
            (
                "plan",
                ("--target TARGET", "--operation"),
                "--target ios-production --operation metadata",
            ),
            (
                "diff",
                ("--target TARGET", "--before PATH", "--after PATH"),
                "--target ios-production --before before.json --after after.json",
            ),
        ):
            with self.subTest(command=command):
                out = io.StringIO()
                err = io.StringIO()
                with (
                    contextlib.redirect_stdout(out),
                    contextlib.redirect_stderr(err),
                    self.assertRaises(SystemExit) as result,
                ):
                    self.cli.main([command, "--help"])
                self.assertEqual(result.exception.code, 0)
                self.assertEqual(err.getvalue(), "")
                usage = " ".join(out.getvalue().split("\n\n", 1)[0].split())
                self.assertIn(f" {command} ", usage)
                for flag in flags:
                    self.assertIn(flag, usage)
                self.assertIn(
                    f'python3 -B -m app_store_assets {command} --root "$APP_ROOT" {example}',
                    " ".join(out.getvalue().split()),
                )

    def test_no_effect_modules_are_distributed_or_loaded(self):
        self.call("doctor")
        for name in (
            "commands",
            "providers",
            "provider_python",
            "provider_ruby",
            "generation",
            "builds",
            "execution",
        ):
            self.assertFalse((ROOT / "app_store_assets" / f"{name}.py").exists())
            self.assertNotIn("app_store_assets." + name, sys.modules)
        self.assertFalse(hasattr(module("metadata"), "download_snapshot"))

    def test_unsupported_commands_and_credential_flags_rejected_before_profile_read(
        self,
    ):
        with patch.object(
            module("planning"),
            "load_profile",
            side_effect=AssertionError("profile touched"),
        ):
            for command in (
                "execute",
                "download",
                "generate",
                "regenerate",
                "build",
                "verify",
            ):
                with self.assertRaises(SystemExit) as error:
                    self.call(command)
                self.assertEqual(error.exception.code, 2)
            with self.assertRaises(SystemExit):
                self.call("doctor", "--auth-file", "private.json")

    def test_dry_run_plan_fails_on_invalid_inputs(self):
        self.profile["targets"]["production"].pop("metadata")
        write_json(self.root / "store-upload.json", self.profile)
        code, out, err = self.call("plan", "--operation", "metadata", "--dry-run")
        self.assertEqual(code, 2)
        self.assertFalse((self.root / "build").exists())
