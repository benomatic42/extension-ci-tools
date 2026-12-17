from contextlib import redirect_stdout
import io
from pathlib import Path, PureWindowsPath
import subprocess
import tempfile
import unittest

from unittest import mock

import deploy_artifacts
from deploy_artifacts import DeploymentError, deploy_extensions, discover_extensions


class DeployArtifactsTest(unittest.TestCase):
    def test_discovery_is_sorted_and_keeps_first_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "a" / "v1" / "linux_amd64" / "quack.duckdb_extension"
            duplicate = root / "b" / "v1" / "linux_amd64" / "quack.duckdb_extension"
            wasm = root / "a" / "v1" / "wasm_eh" / "web.duckdb_extension.wasm"
            for path in (first, duplicate, wasm):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            output = io.StringIO()
            with redirect_stdout(output):
                extensions = discover_extensions(root)
            self.assertEqual(
                extensions,
                [
                    ("linux_amd64", "quack", first),
                    ("wasm_eh", "web", wasm),
                ],
            )
            self.assertIn(
                "skipping duplicate extension 'quack' for linux_amd64",
                output.getvalue(),
            )

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_deploy_invokes_script_for_each_extension(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            extension = root / "v1.2.3" / "linux_amd64" / "quack.duckdb_extension"
            extension.parent.mkdir(parents=True)
            extension.write_text("binary", encoding="utf-8")
            deploy_extensions(
                root,
                PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                "abc123",
                "v1.2.3",
                "bucket",
                True,
                False,
            )
            command = run.call_args.args[0]
            self.assertEqual(
                command[:7],
                [
                    "duckdb/scripts/extension-upload-single.sh",
                    "quack",
                    "abc123",
                    "v1.2.3",
                    "linux_amd64",
                    "bucket",
                    "true",
                ],
            )
            self.assertEqual(command[7], "false")
            self.assertTrue(command[8])
            self.assertNotIn("\\", command[8])
            run.assert_called_once_with(command, check=True)

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_deploys_same_extension_for_each_architecture_serially(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for architecture in ("osx_arm64", "linux_amd64", "wasm_eh"):
                suffix = (
                    ".duckdb_extension.wasm"
                    if architecture.startswith("wasm_")
                    else ".duckdb_extension"
                )
                extension = root / "v1" / architecture / f"quack{suffix}"
                extension.parent.mkdir(parents=True, exist_ok=True)
                extension.write_text("binary", encoding="utf-8")

            deploy_extensions(
                root,
                PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                "abc123",
                None,
                "bucket",
                True,
                False,
            )

            self.assertEqual(
                [
                    (call.args[0][4], call.args[0][1])
                    for call in run.call_args_list
                ],
                [
                    ("linux_amd64", "quack"),
                    ("osx_arm64", "quack"),
                    ("wasm_eh", "quack"),
                ],
            )

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_deploy_filters_requested_extensions(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("httpfs", "json"):
                extension = root / "v1" / "linux_amd64" / f"{name}.duckdb_extension"
                extension.parent.mkdir(parents=True, exist_ok=True)
                extension.write_text("binary", encoding="utf-8")

            deploy_extensions(
                root,
                PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                "abc123",
                None,
                "bucket",
                False,
                True,
                {"httpfs"},
            )

            command = run.call_args.args[0]
            self.assertEqual(command[1], "httpfs")
            run.assert_called_once_with(command, check=True)

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_deploy_reports_requested_extensions_missing_per_architecture(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            linux = root / "v1" / "linux_amd64" / "json.duckdb_extension"
            wasm = root / "v1" / "wasm_eh" / "httpfs.duckdb_extension.wasm"
            for extension in (linux, wasm):
                extension.parent.mkdir(parents=True, exist_ok=True)
                extension.write_text("binary", encoding="utf-8")

            with self.assertRaisesRegex(
                DeploymentError,
                "linux_amd64: requested extensions not found: httpfs",
            ):
                deploy_extensions(
                    root,
                    PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                    "abc123",
                    None,
                    "bucket",
                    False,
                    True,
                    {"httpfs"},
                )
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][4], "wasm_eh")

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_deploy_continues_after_failure_and_fails_at_end(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("first", "second"):
                extension = (
                    root / "v1" / "linux_amd64" / f"{name}.duckdb_extension"
                )
                extension.parent.mkdir(parents=True, exist_ok=True)
                extension.write_text("binary", encoding="utf-8")
            run.side_effect = [
                subprocess.CalledProcessError(7, ["upload"]),
                None,
            ]

            with self.assertRaisesRegex(
                DeploymentError,
                "linux_amd64/first: upload command exited with 7",
            ):
                deploy_extensions(
                    root,
                    PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                    "abc123",
                    None,
                    "bucket",
                    False,
                    True,
                )
            self.assertEqual(run.call_count, 2)
            self.assertEqual(
                [call.args[0][1] for call in run.call_args_list],
                ["first", "second"],
            )

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_dev_build_deploys_under_its_ten_character_source_id(self, run):
        # A dev build of DuckDB writes its extensions to repository/<SourceID>/,
        # the first 10 characters of the commit, and looks them up there.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            extension = root / "91843abe6b" / "linux_amd64" / "quack.duckdb_extension"
            extension.parent.mkdir(parents=True)
            extension.write_text("binary", encoding="utf-8")
            deploy_extensions(
                root,
                PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                "abc123",
                None,
                "bucket",
                True,
                False,
            )
            self.assertEqual(run.call_args.args[0][3], "91843abe6b")

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_staged_alpha_build_deploys_under_its_version(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for architecture in ("linux_amd64", "wasm_eh"):
                suffix = ".duckdb_extension.wasm" if architecture == "wasm_eh" else ".duckdb_extension"
                extension = root / "v2.1.0-alpha61618" / architecture / f"quack{suffix}"
                extension.parent.mkdir(parents=True)
                extension.write_text("binary", encoding="utf-8")
            deploy_extensions(
                root,
                PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                "abc123",
                None,
                "bucket",
                True,
                True,
            )
            self.assertEqual(
                [call.args[0][3] for call in run.call_args_list],
                ["v2.1.0-alpha61618", "v2.1.0-alpha61618"],
            )

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_deploy_warns_and_uses_the_build_layout_over_a_given_version(self, run):
        # An older deploy.yml still passes git's abbreviation of the commit.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            extension = root / "91843abe6b" / "linux_amd64" / "quack.duckdb_extension"
            extension.parent.mkdir(parents=True)
            extension.write_text("binary", encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                deploy_extensions(
                    root,
                    PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                    "abc123",
                    "91843abe6b8",
                    "bucket",
                    True,
                    False,
                )
            self.assertIn(
                "built for DuckDB 91843abe6b, not 91843abe6b8", output.getvalue()
            )
            self.assertEqual(run.call_args.args[0][3], "91843abe6b")

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_deploy_refuses_a_folder_duckdb_never_looks_in(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commit = "91843abe6b8c0123456789abcdef0123456789ab"
            extension = root / commit / "linux_amd64" / "quack.duckdb_extension"
            extension.parent.mkdir(parents=True)
            extension.write_text("binary", encoding="utf-8")
            with self.assertRaisesRegex(
                DeploymentError,
                f"use the DuckDB folder '{commit}'",
            ):
                deploy_extensions(
                    root,
                    PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                    "abc123",
                    None,
                    "bucket",
                    True,
                    False,
                )
            run.assert_not_called()

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_command_line_takes_the_duckdb_version_from_the_layout(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            extension = root / "91843abe6b" / "linux_amd64" / "quack.duckdb_extension"
            extension.parent.mkdir(parents=True)
            extension.write_text("binary", encoding="utf-8")
            argv = [
                "deploy_artifacts.py",
                "--root",
                str(root),
                "--script",
                "upload.sh",
                "--extension-version",
                "abc123",
                "--bucket",
                "bucket",
                "--latest",
            ]
            with mock.patch("sys.argv", argv), redirect_stdout(io.StringIO()):
                deploy_artifacts.main()
            self.assertEqual(run.call_args.args[0][3], "91843abe6b")

    @mock.patch("deploy_artifacts.subprocess.run")
    def test_deploy_refuses_artifacts_of_several_duckdb_versions(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for version in ("91843abe6b", "v2.1.0-alpha61618"):
                extension = root / version / "linux_amd64" / "quack.duckdb_extension"
                extension.parent.mkdir(parents=True)
                extension.write_text("binary", encoding="utf-8")
            with self.assertRaisesRegex(
                DeploymentError,
                "more than one DuckDB version: 91843abe6b, v2.1.0-alpha61618",
            ):
                deploy_extensions(
                    root,
                    PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                    "abc123",
                    None,
                    "bucket",
                    True,
                    False,
                )
            run.assert_not_called()

    def test_deploy_fails_when_no_artifacts_are_found(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(
                FileNotFoundError,
                "no extension binaries found",
            ):
                deploy_extensions(
                    Path(directory),
                    PureWindowsPath(r"duckdb\scripts\extension-upload-single.sh"),
                    "abc123",
                    None,
                    "bucket",
                    False,
                    True,
                )


if __name__ == "__main__":
    unittest.main()
