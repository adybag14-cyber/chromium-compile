import contextlib
import importlib.util
import io
import json
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from unittest import mock

ROOT = pathlib.Path(__file__).parents[1]
PATH = ROOT / "scripts" / "chromium_windows_pipeline.py"
if str(PATH.parent) not in sys.path:
    sys.path.insert(0, str(PATH.parent))
SPEC = importlib.util.spec_from_file_location("chromium_windows_pipeline", PATH)
assert SPEC and SPEC.loader
pipeline = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = pipeline
SPEC.loader.exec_module(pipeline)

# Historical checkpoint fixtures must not inherit the current hosted image.
CHECKPOINT_FIXTURE_RUNNER_ENV = {
    "RUNNER_OS": "Windows",
    "ImageOS": "win25-vs2026",
    "ImageVersion": "20260824.214.3",
}


class WindowsI686PipelineTests(unittest.TestCase):
    def test_stable_subbranch_gitiles_positions_are_exact(self):
        for position in ("refs/branch-heads/8127_36@{#32}",
                         "refs/branch-heads/8127_36@{#35}",
                         "refs/branch-heads/8154_18@{#5}"):
            with self.subTest(position=position):
                self.assertEqual(pipeline.validate_chromium_commit_position(position, "tag"), position)
        for branch in ("8127_", "_36", "8127_00", "8127_036", "8127_a", "8127_36_1",
                       "8127/36", "8127-36", "8127 36"):
            with self.subTest(branch=branch), self.assertRaises(pipeline.WindowsPipelineError):
                pipeline.validate_chromium_commit_position("refs/branch-heads/" + branch + "@{#35}", "tag")

    def test_checkpoint_read_recovers_503_and_non_json_but_is_bounded(self):
        args = ["api", "repos/owner/project/actions/runs/48518624097"]
        response = subprocess.CompletedProcess([], 0, '{"head_sha":"unexpected"}', "")
        invalid = subprocess.CompletedProcess([], 0, "not available", "")
        with mock.patch.dict(pipeline.os.environ, {"GH_TOKEN": "test"}), \
             mock.patch.object(pipeline.time, "sleep") as sleep, \
             mock.patch.object(pipeline, "_run", side_effect=[
                 pipeline.InfrastructureError("gh: HTTP 503"), invalid, response,
             ]) as run:
            self.assertEqual(pipeline._gh_json(args), {"head_sha": "unexpected"})
            self.assertEqual(sleep.call_args_list, [mock.call(1), mock.call(3)])
            self.assertTrue(all(call.args[0] == ["gh", *args] for call in run.call_args_list))
        with mock.patch.dict(pipeline.os.environ, {"GH_TOKEN": "test"}), \
             mock.patch.object(pipeline.time, "sleep"), \
             mock.patch.object(pipeline, "_run", return_value=invalid) as run:
            with self.assertRaisesRegex(pipeline.InfrastructureError, "malformed"):
                pipeline._gh_json(args)
            self.assertEqual(run.call_count, 3)
            with self.assertRaisesRegex(pipeline.WindowsPipelineError, "Unexpected checkpoint"):
                pipeline._gh_json([*args, "-X", "POST"])
            self.assertEqual(run.call_count, 3)

    @staticmethod
    def _write_xz_tar(path: pathlib.Path, members: list[tuple[str, bytes]]) -> None:
        with tarfile.open(path, "w:xz") as archive:
            for name, payload in members:
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))

    def test_source_extraction_preserves_unicode_bytes_timestamps_and_hardlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            archive_path = root / "source.tar.xz"
            names = ["plain.txt", "\u65e5\u672c\u8a9e.txt", "nested/\U0001f428.txt"]
            with tarfile.open(archive_path, "w:xz", format=tarfile.PAX_FORMAT) as archive:
                for name in names:
                    info = tarfile.TarInfo("chromium-1.2.3.4/" + name)
                    info.size = 5
                    info.mtime = 1234567890
                    archive.addfile(info, io.BytesIO(b"probe"))
                link = tarfile.TarInfo("chromium-1.2.3.4/linked.txt")
                link.type = tarfile.LNKTYPE
                link.mtime = 1234567890
                link.linkname = "chromium-1.2.3.4/" + names[1]
                archive.addfile(link)
            destination = root / "src"
            pipeline.extract_source_archive(archive_path, destination, "1.2.3.4")
            for name in names + ["linked.txt"]:
                self.assertEqual((destination / name).read_bytes(), b"probe")
                self.assertEqual(int((destination / name).stat().st_mtime), 1234567890)
            self.assertTrue((destination / "linked.txt").samefile(destination / names[1]))
            self.assertFalse((destination / "chromium-1.2.3.4").exists())

    def test_source_extraction_rejects_path_and_link_escapes(self):
        cases = [
            ("chromium-1.2.3.4/../outside", tarfile.REGTYPE, ""),
            ("different-root/outside", tarfile.REGTYPE, ""),
            ("chromium-1.2.3.4/link", tarfile.SYMTYPE, "../outside"),
            ("chromium-1.2.3.4/link", tarfile.LNKTYPE, "outside"),
        ]
        for name, kind, target in cases:
            with self.subTest(name=name, target=target), tempfile.TemporaryDirectory() as temp:
                root = pathlib.Path(temp)
                outside = root / "outside"
                outside.write_bytes(b"untouched")
                archive_path = root / "source.tar.xz"
                with tarfile.open(archive_path, "w:xz") as archive:
                    info = tarfile.TarInfo(name)
                    info.type = kind
                    info.linkname = target
                    archive.addfile(info)
                with self.assertRaises((pipeline.WindowsPipelineError, tarfile.FilterError)):
                    pipeline.extract_source_archive(archive_path, root / "src", "1.2.3.4")
                self.assertEqual(outside.read_bytes(), b"untouched")

    def test_source_extraction_does_not_overwrite_an_existing_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = pathlib.Path(temp) / "src"
            destination.mkdir()
            sentinel = destination / "keep"
            sentinel.write_text("untouched")
            with self.assertRaisesRegex(pipeline.WindowsPipelineError, "fresh empty"):
                pipeline.extract_source_archive(pathlib.Path(temp) / "missing.tar.xz", destination, "1.2.3.4")
            self.assertEqual(sentinel.read_text(), "untouched")

    def test_runner_command_files_are_scoped_to_runner_temp(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            command_dir = root / "_runner_file_commands"
            command_dir.mkdir()
            expected = command_dir / "set_output_abcdefgh"
            with mock.patch.dict(
                pipeline.os.environ,
                {"RUNNER_TEMP": str(root), "GITHUB_OUTPUT": str(expected)},
                clear=False,
            ):
                self.assertEqual(
                    pipeline._runner_command_file("GITHUB_OUTPUT", "set_output_"),
                    expected.resolve(),
                )
            with mock.patch.dict(
                pipeline.os.environ,
                {
                    "RUNNER_TEMP": str(root),
                    "GITHUB_OUTPUT": str(root / "set_output_abcdefgh"),
                },
                clear=False,
            ):
                with self.assertRaises(pipeline.WindowsPipelineError):
                    pipeline._runner_command_file("GITHUB_OUTPUT", "set_output_")

    def test_machine_json_commands_keep_diagnostics_off_stdout(self):
        cases = (
            (
                "verify_checkpoint_run",
                [
                    "verify-checkpoint-run",
                    "--repository",
                    "owner/repository",
                    "--run-id",
                    "1",
                    "--version",
                    "1.2.3.4",
                    "--expected-stage",
                    "1",
                    "--expected-ref",
                    "main",
                    "--expected-sha",
                    "a" * 40,
                    "--artifact-name",
                    "checkpoint",
                ],
            ),
            (
                "verify_completed_build_run",
                [
                    "verify-build-run",
                    "--repository",
                    "owner/repository",
                    "--run-id",
                    "1",
                    "--version",
                    "1.2.3.4",
                    "--expected-ref",
                    "main",
                    "--expected-sha",
                    "a" * 40,
                ],
            ),
            (
                "validate_release_bundle",
                [
                    "validate-release-bundle",
                    ".",
                    "--version",
                    "1.2.3.4",
                    "--expected-run-id",
                    "1",
                    "--expected-sha",
                    "a" * 40,
                ],
            ),
        )
        expected = {"machine": "json"}
        for function_name, argv in cases:
            with self.subTest(command=argv[0]):
                stdout = io.StringIO()
                stderr = io.StringIO()

                def noisy_result(*_args, **_kwargs):
                    print("+ gh api trusted/diagnostic")
                    return expected

                with (
                    mock.patch.object(
                        pipeline,
                        function_name,
                        side_effect=noisy_result,
                    ),
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    self.assertEqual(pipeline.main(argv), 0)
                self.assertEqual(json.loads(stdout.getvalue()), expected)
                self.assertIn("+ gh api trusted/diagnostic", stderr.getvalue())
                self.assertNotIn("+ gh api", stdout.getvalue())

    def test_port_config_files_have_checkout_stable_lf_policy(self):
        attributes = {
            line.strip()
            for line in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        for relative in pipeline.PORT_CONFIG_FILES:
            with self.subTest(relative=relative):
                self.assertIn(f"/{relative} text eol=lf", attributes)

    def test_command_wrapper_rejects_unlisted_executable_before_spawn(self):
        with mock.patch.object(pipeline.subprocess, "run") as run:
            with self.assertRaisesRegex(
                pipeline.WindowsPipelineError, "outside the Windows pipeline allowlist"
            ):
                pipeline._run(["attacker-controlled.exe", "argument"])
        run.assert_not_called()

    def test_command_wrapper_allows_pinned_7za_preflight(self):
        completed = pipeline.subprocess.CompletedProcess(
            ["7za.exe", "i"], 0, None, ""
        )
        with mock.patch.object(
            pipeline.subprocess, "run", return_value=completed
        ) as run:
            result = pipeline._run(["7za.exe", "i"])
        self.assertEqual(result.returncode, 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["7za.exe", "i"])

    def test_command_wrapper_can_quietly_discard_large_dry_run_output(self):
        completed = pipeline.subprocess.CompletedProcess(["ninja.exe"], 0, None, "")
        with mock.patch.object(
            pipeline.subprocess, "run", return_value=completed
        ) as run:
            pipeline._run(["ninja.exe", "-n", "chrome"], discard_stdout=True)
        self.assertIs(run.call_args.kwargs["stdout"], pipeline.subprocess.DEVNULL)
        self.assertIs(run.call_args.kwargs["stderr"], pipeline.subprocess.PIPE)

    def test_dawn_generator_output_is_confined_to_generated_output_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            out = source / "out/Release_x86_win"
            out.mkdir(parents=True)
            resolved = pipeline._gn_generated_output_under_out(
                source,
                out,
                "//out/Release_x86_win/gen/src/tint/lang/core/enums.h",
            )
            self.assertEqual(
                resolved,
                out / "gen/src/tint/lang/core/enums.h",
            )
            for unsafe in (
                "//out/Other/gen/src/tint/enums.h",
                "gen/../escape.h",
                "obj/third_party/dawn/generator.stamp",
                "C:/escape.h",
            ):
                with self.subTest(unsafe=unsafe):
                    with self.assertRaises(pipeline.WindowsPipelineError):
                        pipeline._gn_generated_output_under_out(source, out, unsafe)

    def test_dawn_generator_preflight_executes_real_ninja_output(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            out = source / "out/Release_x86_win"
            out.mkdir(parents=True)
            declared = (
                out / "gen/src/tint/lang/core/enums.h",
                out / "gen/src/tint/lang/wgsl/enums.cc",
            )

            def run(command, **_kwargs):
                if "desc" in command:
                    stdout = "\n".join(
                        "//out/Release_x86_win/"
                        + path.relative_to(out).as_posix()
                        for path in declared
                    )
                    return pipeline.subprocess.CompletedProcess(
                        command, 0, stdout + "\n", ""
                    )
                for path in declared:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("generated\n", encoding="utf-8")
                return pipeline.subprocess.CompletedProcess(command, 0, None, "")

            with mock.patch.object(pipeline, "_run", side_effect=run) as runner:
                stats = pipeline.validate_dawn_source_generator(
                    source,
                    out,
                    pathlib.Path("gn.exe"),
                    pathlib.Path("ninja.exe"),
                    {"GOTOOLCHAIN": "local"},
                )
            self.assertEqual(stats["label"], pipeline.DAWN_GENERATOR_LABEL)
            self.assertEqual(stats["output_count"], 2)
            self.assertEqual(
                runner.call_args_list[1].args[0][-1],
                "gen/src/tint/lang/core/enums.h",
            )

    def test_windows_resume_normalizes_inputs_without_touching_output(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            tool = source / "third_party/tool/bin/tool.exe"
            output = source / "out/Release_x86_win/obj/already-built.obj"
            tool.parent.mkdir(parents=True)
            output.parent.mkdir(parents=True)
            tool.write_bytes(b"tool")
            output.write_bytes(b"object")
            symlink = source / "tool-link.exe"
            try:
                symlink.symlink_to(tool)
            except OSError:
                symlink = None
            output_epoch = 1_700_000_000
            pipeline.os.utime(output, (output_epoch, output_epoch))

            stats = pipeline.normalize_windows_resume_inputs(
                source, epoch=pipeline.WINDOWS_RESUME_INPUT_EPOCH
            )

            self.assertEqual(int(tool.stat().st_mtime), pipeline.WINDOWS_RESUME_INPUT_EPOCH)
            self.assertEqual(
                int(tool.parent.stat().st_mtime), pipeline.WINDOWS_RESUME_INPUT_EPOCH
            )
            self.assertEqual(int(source.stat().st_mtime), pipeline.WINDOWS_RESUME_INPUT_EPOCH)
            self.assertEqual(int(output.stat().st_mtime), output_epoch)
            self.assertGreaterEqual(stats["files"], 1)
            self.assertGreaterEqual(stats["directories"], 3)
            if symlink is not None:
                self.assertEqual(
                    int(symlink.lstat().st_mtime), pipeline.WINDOWS_RESUME_INPUT_EPOCH
                )
                self.assertEqual(stats["symlinks"], 1)

    def test_windows_resume_epoch_is_above_native_ninja_error_boundary(self):
        self.assertLessEqual(
            pipeline.WINDOWS_LEGACY_RESUME_INPUT_EPOCH,
            pipeline.WINDOWS_NINJA_TIMESTAMP_ZERO_EPOCH,
        )
        self.assertGreater(
            pipeline.WINDOWS_RESUME_INPUT_EPOCH,
            pipeline.WINDOWS_NINJA_TIMESTAMP_ZERO_EPOCH,
        )
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            source.mkdir()
            with self.assertRaisesRegex(
                pipeline.WindowsPipelineError,
                "Windows resume input epoch must be between",
            ):
                pipeline.normalize_windows_resume_inputs(
                    source,
                    epoch=pipeline.WINDOWS_LEGACY_RESUME_INPUT_EPOCH,
                )

    def test_restored_windows_output_rebases_only_ninja_unsafe_mtimes(self):
        with tempfile.TemporaryDirectory() as temp:
            out = pathlib.Path(temp) / pipeline.OUT_NAME
            unsafe_output = out / "gen/copied.ts"
            safe_output = out / "obj/already-built.obj"
            ninja_log = out / ".ninja_log"
            ninja_deps = out / ".ninja_deps"
            unsafe_output.parent.mkdir(parents=True)
            safe_output.parent.mkdir(parents=True)
            unsafe_output.write_text("copied\n", encoding="utf-8")
            safe_output.write_bytes(b"compiled")
            ninja_log.write_text(
                "# ninja log v5\n1\t2\t3\tobj/already-built.obj\tdeadbeef\n",
                encoding="utf-8",
            )
            ninja_deps.write_bytes(b"exact dependency database")
            safe_ns = 1_700_000_000_123_456_700
            legacy_ns = pipeline.WINDOWS_LEGACY_RESUME_INPUT_EPOCH * 1_000_000_000
            pipeline.os.utime(unsafe_output, ns=(legacy_ns, legacy_ns))
            pipeline.os.utime(safe_output, ns=(safe_ns, safe_ns))
            pipeline.os.utime(ninja_log, ns=(legacy_ns, legacy_ns))
            pipeline.os.utime(ninja_deps, ns=(legacy_ns, legacy_ns))
            for directory in (unsafe_output.parent, safe_output.parent, out):
                pipeline.os.utime(directory, ns=(legacy_ns, legacy_ns))
            protected = {
                path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in (safe_output, ninja_log, ninja_deps)
            }

            stats = pipeline.rebase_windows_ninja_unsafe_output_mtimes(out)

            self.assertEqual(
                unsafe_output.stat().st_mtime_ns,
                pipeline.WINDOWS_RESUME_INPUT_EPOCH * 1_000_000_000,
            )
            self.assertEqual(stats["files_rebased"], 1)
            self.assertEqual(stats["directories_rebased"], 3)
            self.assertEqual(stats["progress_databases_preserved"], 2)
            self.assertEqual(
                stats["ninja_timestamp_zero_epoch"],
                pipeline.WINDOWS_NINJA_TIMESTAMP_ZERO_EPOCH,
            )
            for path, before in protected.items():
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_reused_windows_graph_never_runs_gn_gen_and_requires_clean_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            out = source / "out" / pipeline.OUT_NAME
            out.mkdir(parents=True)
            (out / "args.gn").write_text(pipeline.WINDOWS_GN_ARGS, encoding="utf-8")
            (out / "build.ninja").write_text("rule noop\n", encoding="utf-8")
            clean = pipeline.subprocess.CompletedProcess(
                ["ninja.exe"], 0, "ninja: no work to do.\n", ""
            )
            with mock.patch.object(pipeline, "_run", return_value=clean) as run, mock.patch.object(
                pipeline,
                "_validate_configured_gn_graph",
                return_value=out,
            ) as validate, mock.patch.object(
                pipeline,
                "revalidate_restored_gn_manifest",
                return_value={"stamp_refreshed": True},
            ) as revalidate:
                result = pipeline.reuse_restored_gn_graph(
                    source,
                    pathlib.Path("gn.exe"),
                    pathlib.Path("ninja.exe"),
                    {},
                    visual_studio=pathlib.Path("vs"),
                    windows_build_timestamp=1_785_646_800,
                )
            self.assertEqual(result, out)
            self.assertEqual(run.call_args.args[0][-2:], ["-n", "build.ninja"])
            self.assertIn("explain", run.call_args.args[0])
            self.assertNotIn("gen", run.call_args.args[0])
            revalidate.assert_called_once()
            validate.assert_called_once()

            dirty = pipeline.subprocess.CompletedProcess(
                ["ninja.exe"], 0, "[1/1] ACTION //build:gn_run_binary\n", ""
            )
            with mock.patch.object(pipeline, "_run", return_value=dirty), mock.patch.object(
                pipeline,
                "revalidate_restored_gn_manifest",
                return_value={"stamp_refreshed": True},
            ):
                with self.assertRaisesRegex(
                    pipeline.WindowsPipelineError, "refusing silent graph regeneration"
                ):
                    pipeline.reuse_restored_gn_graph(
                        source,
                        pathlib.Path("gn.exe"),
                        pathlib.Path("ninja.exe"),
                        {},
                        visual_studio=pathlib.Path("vs"),
                        windows_build_timestamp=1_785_646_800,
                    )

    def test_restored_gn_manifest_revalidates_only_the_zero_byte_stamp(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            source = root / "src"
            out = source / "out" / pipeline.OUT_NAME
            visual_studio = root / "Program Files/Microsoft Visual Studio/18/Enterprise"
            windows_kits = root / "Program Files (x86)/Windows Kits/10"
            netfx_sdk = windows_kits.parent / "NETFXSDK"
            vs_dep = visual_studio / "VC/Tools/MSVC/14.51/include"
            kits_dep = windows_kits / "include/10.0.28000.0/shared"
            netfx_dep = netfx_sdk / "4.8.1/include/um"
            for directory in (out, vs_dep, kits_dep, netfx_dep):
                directory.mkdir(parents=True)
            source_dep = source / "BUILD.gn"
            source_dep.write_text("group(\"fixture\") {}\n", encoding="utf-8")
            args_gn = out / "args.gn"
            args_gn.write_text(pipeline.WINDOWS_GN_ARGS, encoding="utf-8")
            gn = root / "gn" / "gn.exe"
            pinned_command = subprocess.list2cmdline([gn.as_posix().replace(":", "$:")])
            build_ninja = out / "build.ninja"
            build_ninja.write_text(
                "\n".join(
                    (
                        "ninja_required_version = 1.7.2",
                        "",
                        "rule gn",
                        f"  command = {pinned_command} --root=../.. -q --regeneration gen .",
                        "  pool = console",
                        "  description = Regenerating ninja files",
                        "",
                        "build build.ninja.stamp: gn",
                        "  generator = 1",
                        "  depfile = build.ninja.d",
                        "",
                        "build build.ninja: phony build.ninja.stamp",
                        "  generator = 1",
                        "",
                    )
                ),
                encoding="utf-8",
            )

            def escaped(path):
                return path.as_posix().replace(" ", "\\ ")

            depfile = out / "build.ninja.d"
            depfile.write_text(
                "build.ninja.stamp: ../../BUILD.gn "
                + escaped(vs_dep)
                + " "
                + escaped(kits_dep)
                + " "
                + escaped(netfx_dep)
                + "\n",
                encoding="utf-8",
            )
            stamp = out / "build.ninja.stamp"
            stamp.touch()
            ninja_log = out / ".ninja_log"
            ninja_log.write_text("# ninja log v5\n1\t2\t0\tobj/a.obj\tdeadbeef\n", encoding="utf-8")
            ninja_deps = out / ".ninja_deps"
            ninja_deps.write_bytes(b"deps-fixture")
            completed_output = out / "obj/a.obj"
            completed_output.parent.mkdir()
            completed_output.write_bytes(b"compiled-output")

            fixture_now_ns = pipeline.time.time_ns()
            old_ns = fixture_now_ns - 20_000_000_000
            source_ns = 946_684_800_000_000_000
            external_ns = fixture_now_ns - 10_000_000_000
            pipeline.os.utime(source_dep, ns=(source_ns, source_ns))
            pipeline.os.utime(stamp, ns=(old_ns, old_ns))
            pipeline.os.utime(vs_dep, ns=(external_ns, external_ns))
            pipeline.os.utime(kits_dep, ns=(external_ns, external_ns))
            original_graph = build_ninja.read_text(encoding="utf-8")
            build_ninja.write_text(original_graph.replace("/gn/gn.exe", "/other/gn.exe"), encoding="utf-8")
            with self.assertRaisesRegex(pipeline.WindowsPipelineError, "pinned GN executable"):
                pipeline.revalidate_restored_gn_manifest(
                    source, out, gn=gn, visual_studio=visual_studio, windows_kits_root=windows_kits
                )
            build_ninja.write_text(original_graph, encoding="utf-8")
            protected = {
                path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in (
                    args_gn,
                    build_ninja,
                    depfile,
                    ninja_log,
                    ninja_deps,
                    completed_output,
                )
            }

            stats = pipeline.revalidate_restored_gn_manifest(
                source,
                out,
                gn=gn,
                visual_studio=visual_studio,
                windows_kits_root=windows_kits,
            )

            self.assertEqual(stats["dependency_count"], 4)
            self.assertEqual(stats["source_dependency_count"], 1)
            self.assertEqual(stats["external_directory_count"], 3)
            self.assertEqual(stats["trusted_external_root_count"], 3)
            self.assertTrue(stats["stamp_refreshed"])
            self.assertGreater(stamp.stat().st_mtime_ns, external_ns)
            for path, before in protected.items():
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_restored_gn_manifest_rejects_untrusted_external_dependency(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            source = root / "src"
            out = source / "out" / pipeline.OUT_NAME
            visual_studio = root / "vs"
            windows_kits = root / "kits"
            rogue = root / "rogue"
            for directory in (out, visual_studio, windows_kits, rogue):
                directory.mkdir(parents=True)
            (out / "args.gn").write_text(pipeline.WINDOWS_GN_ARGS, encoding="utf-8")
            (out / "build.ninja").write_text(
                "rule gn\n"
                "  command = ../../../gn/gn.exe --root=../.. -q --regeneration gen .\n"
                "build build.ninja.stamp: gn\n"
                "  depfile = build.ninja.d\n"
                "build build.ninja: phony build.ninja.stamp\n",
                encoding="utf-8",
            )
            (out / "build.ninja.d").write_text(
                "build.ninja.stamp: " + rogue.as_posix() + "\n",
                encoding="utf-8",
            )
            (out / "build.ninja.stamp").touch()
            with self.assertRaisesRegex(
                pipeline.WindowsPipelineError, "untrusted absolute input"
            ):
                pipeline.revalidate_restored_gn_manifest(
                    source,
                    out,
                    gn=root / "gn" / "gn.exe",
                    visual_studio=visual_studio,
                    windows_kits_root=windows_kits,
                )

    @unittest.skipUnless(sys.platform == "win32", "Windows reparse-point API test")
    def test_windows_resume_reparse_timestamp_api_does_not_follow_target(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            forced_reparse = source / "forced-reparse"
            source.mkdir()
            forced_reparse.write_bytes(b"fixture")
            concrete_path_type = type(forced_reparse)
            original_is_symlink = concrete_path_type.is_symlink

            def is_symlink(path):
                return path.name == forced_reparse.name or original_is_symlink(path)

            with mock.patch.object(concrete_path_type, "is_symlink", is_symlink):
                stats = pipeline.normalize_windows_resume_inputs(source)

            self.assertEqual(
                int(forced_reparse.stat().st_mtime),
                pipeline.WINDOWS_RESUME_INPUT_EPOCH,
            )
            self.assertEqual(stats["symlinks"], 1)

    def test_windows_reparse_timestamp_always_uses_directory_handle_semantics(self):
        source = (ROOT / "scripts" / "chromium_windows_pipeline.py").read_text(
            encoding="utf-8"
        )
        block = source[
            source.index("def normalize_windows_resume_inputs(") : source.index(
                "def _version_tuple("
            )
        ]
        self.assertIn(
            "flags = file_flag_open_reparse_point | file_flag_backup_semantics",
            block,
        )
        self.assertNotIn("if path.is_dir() or lstat_attributes", block)

    @unittest.skipUnless(sys.platform == "win32", "Windows bsdtar precision test")
    def test_windows_pax_checkpoint_preserves_subsecond_output_mtime(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            output = root / "out" / pipeline.OUT_NAME / "obj/probe.obj"
            output.parent.mkdir(parents=True)
            output.write_bytes(b"probe")
            wanted_ns = 1_787_689_253_123_456_700
            pipeline.os.utime(output, ns=(wanted_ns, wanted_ns))
            before_ns = output.stat().st_mtime_ns
            archive = root / "checkpoint.tar.zst"
            tar = pipeline.shutil.which("tar.exe") or pipeline.shutil.which("tar")
            self.assertIsNotNone(tar)
            pipeline.subprocess.run(
                [
                    tar,
                    "--zstd",
                    "-cf",
                    str(archive),
                    "--format=pax",
                    "-C",
                    str(root / "out"),
                    pipeline.OUT_NAME,
                ],
                check=True,
            )
            restored = root / "restored"
            restored.mkdir()
            pipeline.subprocess.run(
                [tar, "-xf", str(archive), "-C", str(restored)],
                check=True,
            )
            after_ns = (restored / pipeline.OUT_NAME / "obj/probe.obj").stat().st_mtime_ns
            self.assertEqual(after_ns, before_ns)

    def test_ninja_log_progress_counts_unique_outputs_not_rebuild_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            log = pathlib.Path(temp) / ".ninja_log"
            log.write_text(
                "# ninja log v5\n"
                "0\t1\t1\tobj/a.obj\taaaa\n"
                "1\t2\t2\tobj/b.obj\tbbbb\n"
                "2\t3\t3\tobj/a.obj\taaaa\n",
                encoding="utf-8",
            )
            self.assertEqual(pipeline._ninja_log_stats(log), (3, 2))
            self.assertEqual(pipeline._ninja_log_count(log), 3)

    def test_windows_compiler_slice_reserves_checkpoint_termination_margin(self):
        minimum = (
            pipeline.MIN_WINDOWS_COMPILER_SLICE_SECONDS
            + pipeline.WINDOWS_CHECKPOINT_TERMINATION_RESERVE_SECONDS
        )
        self.assertEqual(pipeline.compiler_slice_timeout_seconds(minimum), 0)
        self.assertEqual(
            pipeline.compiler_slice_timeout_seconds(minimum + 1),
            pipeline.MIN_WINDOWS_COMPILER_SLICE_SECONDS + 1,
        )
        self.assertEqual(
            pipeline.compiler_slice_timeout_seconds(18_043),
            17_743,
        )
        for invalid in (-1, True, 1.5, "900"):
            with self.subTest(invalid=invalid), self.assertRaises(
                pipeline.WindowsPipelineError
            ):
                pipeline.compiler_slice_timeout_seconds(invalid)

    def test_windows_ninja_compile_disables_batched_directory_stat_cache(self):
        self.assertEqual(pipeline.MAX_NINJA_CONTROLLER_RESTARTS_PER_SLICE, 8)
        self.assertEqual(
            pipeline._windows_ninja_build_command(
                pathlib.Path("tools/ninja.exe"),
                pathlib.Path("out/Release_x86_win"),
                4,
            ),
            [
                str(pathlib.Path("tools/ninja.exe")),
                "-d",
                "nostatcache",
                "-C",
                str(pathlib.Path("out/Release_x86_win")),
                "-j4",
                "chrome",
                "mini_installer",
            ],
        )

    def test_empty_ninja_controller_exit_routes_by_durable_progress(self):
        with tempfile.TemporaryDirectory() as temp:
            log = pathlib.Path(temp) / "build.log"
            log.write_text(
                "[991/3543] CXX obj/chrome/example.obj\n"
                "ninja: error: \n"
                "ninja: build stopped: .\n",
                encoding="utf-8",
            )
            self.assertTrue(pipeline.is_empty_ninja_controller_exit(log))
            self.assertEqual(
                pipeline.normalize_empty_ninja_controller_status(
                    1,
                    durable_progress=True,
                    build_log=log,
                ),
                pipeline.NINJA_CONTROLLER_ROTATION_EXIT_CODE,
            )
            self.assertEqual(
                pipeline.normalize_empty_ninja_controller_status(
                    1,
                    durable_progress=False,
                    build_log=log,
                ),
                pipeline.NINJA_CONTROLLER_RETRY_EXIT_CODE,
            )
            self.assertEqual(
                pipeline.normalize_empty_ninja_controller_status(
                    2,
                    durable_progress=True,
                    build_log=log,
                ),
                2,
            )

            log.write_text(
                "FAILED: obj/chrome/example.obj\n"
                "clang-cl: error: deterministic source failure\n"
                "ninja: error: \n"
                "ninja: build stopped: .\n",
                encoding="utf-8",
            )
            self.assertFalse(pipeline.is_empty_ninja_controller_exit(log))
            self.assertEqual(
                pipeline.normalize_empty_ninja_controller_status(
                    1,
                    durable_progress=True,
                    build_log=log,
                ),
                1,
            )

    def test_empty_controller_exit_without_unique_progress_requests_fresh_runner(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp) / "work"
            out = root / "src/out" / pipeline.OUT_NAME
            out.mkdir(parents=True)
            ninja = root / "ninja/ninja.exe"
            ninja.parent.mkdir()
            ninja.write_bytes(b"ninja")
            progress = out / ".ninja_log"
            progress.write_text(
                "# ninja log v5\n0\t1\t1\tobj/already-known.obj\taaaa\n",
                encoding="utf-8",
            )
            result_file = root / "build-result.json"

            def controller_exit(_command, **kwargs):
                kwargs["progress_log"].write_text(
                    "# ninja log v5\n"
                    "0\t1\t1\tobj/already-known.obj\taaaa\n"
                    "1\t2\t2\tobj/already-known.obj\taaaa\n",
                    encoding="utf-8",
                )
                kwargs["output_log"].write_text(
                    "[1/2576] COPY obj/already-known.obj\n"
                    "ninja: error: \n"
                    "ninja: build stopped: .\n",
                    encoding="utf-8",
                )
                return 1

            state = mock.Mock(checkpoint_no_progress_streak=1)
            with mock.patch.object(
                pipeline, "validate_work_root", return_value=root
            ), mock.patch.object(
                pipeline, "read_prepared_state", return_value=state
            ), mock.patch.object(
                pipeline.time, "time", return_value=2_000_000_000
            ), mock.patch.object(
                pipeline.time, "monotonic", return_value=1_000
            ), mock.patch.object(
                pipeline.shutil,
                "disk_usage",
                return_value=mock.Mock(free=20 * 1024**3),
            ), mock.patch.object(
                pipeline, "run_with_watchdog", side_effect=controller_exit
            ):
                with self.assertRaisesRegex(
                    pipeline.InfrastructureError, "fresh-runner retry"
                ):
                    pipeline.run_build_slice(
                        work_root=root,
                        result_file=result_file,
                        job_started_at=2_000_000_000,
                        checkpoint_minutes=30,
                        stall_minutes=90,
                        jobs=4,
                    )

            result = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(
                result["status"], pipeline.NINJA_CONTROLLER_RETRY_EXIT_CODE
            )
            self.assertEqual(result["failure_class"], "infrastructure")
            self.assertEqual(result["no_progress_streak"], 1)
            self.assertEqual(result["ninja_entries_before"], 1)
            self.assertEqual(result["ninja_entries_after"], 2)
            self.assertEqual(result["ninja_unique_outputs_before"], 1)
            self.assertEqual(result["ninja_unique_outputs_after"], 1)
            self.assertEqual(
                result["ninja_controller_restarts"],
                pipeline.MAX_NINJA_CONTROLLER_RESTARTS_PER_SLICE,
            )

    def test_empty_controller_exit_restarts_in_place_before_checkpointing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp) / "work"
            out = root / "src/out" / pipeline.OUT_NAME
            out.mkdir(parents=True)
            ninja = root / "ninja/ninja.exe"
            ninja.parent.mkdir()
            ninja.write_bytes(b"ninja")
            progress = out / ".ninja_log"
            progress.write_text(
                "# ninja log v5\n0\t1\t1\tobj/already-known.obj\taaaa\n",
                encoding="utf-8",
            )
            result_file = root / "build-result.json"
            calls = 0

            def controller_then_success(command, **kwargs):
                nonlocal calls
                calls += 1
                self.assertEqual(command[1:3], ["-d", "nostatcache"])
                if calls == 1:
                    kwargs["progress_log"].write_text(
                        "# ninja log v5\n"
                        "0\t1\t1\tobj/already-known.obj\taaaa\n"
                        "1\t2\t2\tobj/already-known.obj\taaaa\n",
                        encoding="utf-8",
                    )
                    kwargs["output_log"].write_text(
                        "[1/2576] COPY obj/already-known.obj\n"
                        "ninja: error: \n"
                        "ninja: build stopped: .\n",
                        encoding="utf-8",
                    )
                    return 1
                with kwargs["progress_log"].open("a", encoding="utf-8") as handle:
                    handle.write("2\t3\t3\tobj/new.obj\tbbbb\n")
                kwargs["output_log"].write_text(
                    "ninja: Entering directory `out/Release_x86_win'\n"
                    "[1/2575] CXX obj/new.obj\n",
                    encoding="utf-8",
                )
                for name in ("chrome.exe", "mini_installer.exe", "chrome.7z"):
                    (out / name).write_bytes(b"output")
                return 0

            state = mock.Mock(checkpoint_no_progress_streak=1)
            with mock.patch.object(
                pipeline, "validate_work_root", return_value=root
            ), mock.patch.object(
                pipeline, "read_prepared_state", return_value=state
            ), mock.patch.object(
                pipeline.time, "time", return_value=2_000_000_000
            ), mock.patch.object(
                pipeline.time, "monotonic", return_value=1_000
            ), mock.patch.object(
                pipeline.shutil,
                "disk_usage",
                return_value=mock.Mock(free=20 * 1024**3),
            ), mock.patch.object(
                pipeline, "run_with_watchdog", side_effect=controller_then_success
            ) as watchdog:
                result = pipeline.run_build_slice(
                    work_root=root,
                    result_file=result_file,
                    job_started_at=2_000_000_000,
                    checkpoint_minutes=30,
                    stall_minutes=90,
                    jobs=4,
                )

            self.assertEqual(watchdog.call_count, 2)
            self.assertTrue(result["complete"])
            self.assertEqual(result["status"], 0)
            self.assertEqual(result["no_progress_streak"], 0)
            self.assertEqual(result["ninja_controller_restarts"], 1)
            self.assertEqual(result["ninja_entries_before"], 1)
            self.assertEqual(result["ninja_entries_after"], 3)
            self.assertEqual(result["ninja_unique_outputs_before"], 1)
            self.assertEqual(result["ninja_unique_outputs_after"], 2)

    def test_gitiles_critical_file_fetch_retries_transient_http_and_uses_show_endpoint(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def geturl(self):
                return "https://chromium.googlesource.com/chromium/src/+show/refs/tags/153.0.8010.12/docs/windows_build_instructions.md?format=TEXT"

            def read(self, _limit):
                import base64

                return base64.b64encode(b"proof")

        transient = urllib.error.HTTPError(
            "https://chromium.googlesource.com/", 400, "transient", {}, None
        )
        with mock.patch.object(
            pipeline.urllib.request, "urlopen", side_effect=[transient, Response()]
        ) as opener, mock.patch.object(pipeline.time, "sleep") as sleep:
            self.assertEqual(
                pipeline._fetch_gitiles_bytes(
                    "153.0.8010.12", "docs/windows_build_instructions.md"
                ),
                b"proof",
            )
        self.assertIn("/+show/refs/tags/", opener.call_args.args[0].full_url)
        sleep.assert_called_once_with(1)

    def test_gitiles_tag_identity_is_exact_and_utc_timestamped(self):
        payload = {
            "commit": "971a7443b0c9b0a9b2860529b33331b76077ec62",
            "committer": {"time": "Tue Aug 25 20:20:53 2026"},
            "message": (
                "Incrementing VERSION\n\n"
                "Cr-Commit-Position: refs/branch-heads/8010@{#343}\n"
            ),
        }

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def geturl(self):
                return (
                    "https://chromium.googlesource.com/chromium/src/+/refs/tags/"
                    "153.0.8010.12?format=JSON"
                )

            def read(self, _limit):
                return b")]}'\n" + json.dumps(payload).encode("utf-8")

        with mock.patch.object(
            pipeline.urllib.request, "urlopen", return_value=Response()
        ) as opener, mock.patch.object(pipeline.time, "time", return_value=1_800_000_000):
            identity = pipeline.fetch_gitiles_tag_identity("153.0.8010.12")
        self.assertEqual(
            identity.commit, "971a7443b0c9b0a9b2860529b33331b76077ec62"
        )
        self.assertEqual(identity.commit_position, "refs/branch-heads/8010@{#343}")
        self.assertEqual(identity.timestamp, 1_787_689_253)
        self.assertIn("/+/refs/tags/153.0.8010.12?format=JSON", opener.call_args.args[0].full_url)

    def test_gitiles_tag_identity_rejects_noncanonical_commit_position(self):
        payload = {
            "commit": "a" * 40,
            "committer": {"time": "Tue Aug 25 20:20:53 2026"},
            "message": "Cr-Commit-Position: refs/tags/8010@{#343}\n",
        }

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def geturl(self):
                return (
                    "https://chromium.googlesource.com/chromium/src/+/refs/tags/"
                    "153.0.8010.12?format=JSON"
                )

            def read(self, _limit):
                return b")]}'\n" + json.dumps(payload).encode("utf-8")

        with mock.patch.object(
            pipeline.urllib.request, "urlopen", return_value=Response()
        ), mock.patch.object(pipeline.time, "time", return_value=1_800_000_000):
            with self.assertRaisesRegex(
                pipeline.WindowsPipelineError, "canonical Chromium commit position"
            ):
                pipeline.fetch_gitiles_tag_identity("153.0.8010.12")

    def test_revision_metadata_uses_tag_time_and_preflights_linker_timestamp(self):
        identity = pipeline.ChromiumTagIdentity(
            commit="971a7443b0c9b0a9b2860529b33331b76077ec62",
            commit_position="refs/branch-heads/8010@{#343}",
            committer_time="Tue Aug 25 20:20:53 2026",
            timestamp=1_787_689_253,
        )
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp)
            script = source / "build/compute_build_timestamp.py"
            script.parent.mkdir(parents=True)
            script.write_text("print(1785646800)\n", encoding="utf-8")
            completed = pipeline.subprocess.CompletedProcess(
                ["python3.exe"], 0, "1785646800\n", ""
            )
            with mock.patch.object(pipeline, "_run", return_value=completed) as run:
                timestamp = pipeline.materialize_chromium_revision_metadata(
                    source,
                    pathlib.Path("python3.exe"),
                    {},
                    identity,
                )
            self.assertEqual(timestamp, 1_785_646_800)
            self.assertEqual(
                (source / "build/util/LASTCHANGE").read_text(encoding="utf-8"),
                "LASTCHANGE=971a7443b0c9b0a9b2860529b33331b76077ec62-"
                "refs/branch-heads/8010@{#343}\n",
            )
            self.assertEqual(
                (source / "build/util/LASTCHANGE.committime").read_text(
                    encoding="utf-8"
                ),
                "1787689253\n",
            )
            self.assertEqual(run.call_args.args[0][-1], "default")
            self.assertTrue(run.call_args.kwargs["capture"])

    def test_revision_metadata_rejects_the_negative_linker_timestamp_regression(self):
        identity = pipeline.ChromiumTagIdentity(
            commit="a" * 40,
            commit_position="refs/heads/main@{#1681091}",
            committer_time="Tue Aug 25 20:20:53 2026",
            timestamp=1_787_689_253,
        )
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp)
            script = source / "build/compute_build_timestamp.py"
            script.parent.mkdir(parents=True)
            script.write_text("print(-2142000)\n", encoding="utf-8")
            completed = pipeline.subprocess.CompletedProcess(
                ["python3.exe"], 0, "-2142000\n", ""
            )
            with mock.patch.object(pipeline, "_run", return_value=completed):
                with self.assertRaisesRegex(
                    pipeline.WindowsPipelineError,
                    "Chromium Windows build timestamp must be an integer",
                ):
                    pipeline.materialize_chromium_revision_metadata(
                        source,
                        pathlib.Path("python3.exe"),
                        {},
                        identity,
                    )

    def test_generated_chrome_linker_timestamp_resolves_renamed_executable(self):
        timestamp = "1785646800"

        def run(command, **_kwargs):
            if "deps" in command:
                stdout = (
                    "//chrome:renamed_browser_executable\n"
                    "//chrome:setup_helper\n"
                )
            elif command[-1] == "outputs" and command[-2].endswith(
                ":renamed_browser_executable"
            ):
                stdout = "//out/Release_x86_win/initialexe/chrome.exe\n"
            elif command[-1] == "outputs":
                stdout = "//out/Release_x86_win/setup_helper.exe\n"
            elif command[-1] == "ldflags":
                stdout = f"/MACHINE:X86\n/TIMESTAMP:{timestamp}\n"
            else:
                self.fail(f"Unexpected GN command: {command}")
            return pipeline.subprocess.CompletedProcess(command, 0, stdout, "")

        with mock.patch.object(pipeline, "_run", side_effect=run):
            stats = pipeline.validate_generated_chrome_linker_timestamp(
                pathlib.Path("src"),
                pathlib.Path("out"),
                pathlib.Path("gn.exe"),
                {},
                1_785_646_800,
            )
        self.assertEqual(stats["chrome_executable_dependency_count"], 2)
        self.assertEqual(
            stats["chrome_executable_label"],
            "//chrome:renamed_browser_executable",
        )
        self.assertEqual(stats["timestamp_occurrences"], 1)

        timestamp = "-2142000"
        with mock.patch.object(pipeline, "_run", side_effect=run):
            with self.assertRaisesRegex(
                pipeline.WindowsPipelineError, "observed=.*-2142000"
            ):
                pipeline.validate_generated_chrome_linker_timestamp(
                    pathlib.Path("src"),
                    pathlib.Path("out"),
                    pathlib.Path("gn.exe"),
                    {},
                    1_785_646_800,
                )

    @mock.patch.dict(pipeline.os.environ, CHECKPOINT_FIXTURE_RUNNER_ENV)
    def test_prepared_state_and_checkpoint_bind_tag_and_linker_timestamps(self):
        state = pipeline.PreparedState(
            schema=pipeline.PREPARED_STATE_SCHEMA,
            version="153.0.8010.12",
            source_sha256="a" * 64,
            chromium_commit="b" * 40,
            chromium_commit_position="refs/branch-heads/8010@{#343}",
            chromium_commit_timestamp=1_787_689_253,
            windows_build_timestamp=1_785_646_800,
            depot_tools_revision="c" * 40,
            gn_version="git_revision:" + "d" * 40,
            ninja_package="infra/3pp/tools/ninja/",
            ninja_version="version:3@1.13.2.chromium.1",
            cpython3_version="version:2@3.11.8.chromium.35",
            windows_cipd_tools_sha256="e" * 64,
            windows_gcs_tools_sha256="f" * 64,
            windows_git_tools_sha256="1" * 64,
            clang_revision="llvmorg-23-init-1234-gabcdef",
            sdk_family="10.0.28000.0",
            sdk_servicing="10.0.28000.2270",
            visual_studio_year="2026",
            visual_studio_version="18.0.0",
            port_config_hash_schema=pipeline.PORT_CONFIG_HASH_SCHEMA,
            port_config_sha256="2" * 64,
            checkpoint_no_progress_streak=0,
        )
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            pipeline.write_prepared_state(root, state)
            self.assertEqual(pipeline.read_prepared_state(root), state)
            payload = dict(state.__dict__)
            payload["windows_build_timestamp"] = state.chromium_commit_timestamp + 1
            (root / "prepared-state.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )
            with self.assertRaisesRegex(
                pipeline.WindowsPipelineError, "newer than the tag commit"
            ):
                pipeline.read_prepared_state(root)

        proof = {
            "producer_sha": "3" * 40,
            "run_id": "123",
            "run_attempt": 1,
            "producer_stage": 1,
        }
        manifest = {
            "schema": pipeline.CHECKPOINT_MANIFEST_SCHEMA,
            "checkpoint_contract_version": pipeline.CHECKPOINT_CONTRACT_VERSION,
            "target_os": "win",
            "target_cpu": "x86",
            "output_root": pipeline.OUT_NAME,
            "version": state.version,
            "source_sha256": state.source_sha256,
            "chromium_commit": state.chromium_commit,
            "chromium_commit_position": state.chromium_commit_position,
            "chromium_commit_timestamp": state.chromium_commit_timestamp,
            "windows_build_timestamp": state.windows_build_timestamp,
            "depot_tools_revision": state.depot_tools_revision,
            "gn_version": state.gn_version,
            "ninja_package": state.ninja_package,
            "ninja_version": state.ninja_version,
            "cpython3_version": state.cpython3_version,
            "windows_cipd_tools_sha256": state.windows_cipd_tools_sha256,
            "windows_gcs_tools_sha256": state.windows_gcs_tools_sha256,
            "windows_git_tools_sha256": state.windows_git_tools_sha256,
            "clang_revision": state.clang_revision,
            "sdk_family": state.sdk_family,
            "sdk_servicing": state.sdk_servicing,
            "visual_studio_year": state.visual_studio_year,
            "visual_studio_version": state.visual_studio_version,
            "runner_image": pipeline.os.environ.get("ImageOS", "unknown"),
            "runner_image_version": pipeline.os.environ.get(
                "ImageVersion", "unknown"
            ),
            "resume_input_epoch": pipeline.WINDOWS_RESUME_INPUT_EPOCH,
            "port_config_hash_schema": state.port_config_hash_schema,
            "port_config_sha256": state.port_config_sha256,
            "github_sha": proof["producer_sha"],
            "github_run_id": proof["run_id"],
            "github_run_attempt": proof["run_attempt"],
            "stage": proof["producer_stage"],
            "no_progress_streak": 0,
        }
        compatibility = pipeline._checkpoint_manifest_matches_state(
            manifest, state, proof
        )
        self.assertEqual(compatibility.no_progress_streak, 0)
        self.assertFalse(compatibility.requires_gn_refresh)
        manifest["resume_input_epoch"] = pipeline.WINDOWS_LEGACY_RESUME_INPUT_EPOCH
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError,
            "resume_input_epoch",
        ):
            pipeline._checkpoint_manifest_matches_state(manifest, state, proof)
        legacy_epoch_migration = pipeline.CheckpointMigration(
            run_id=proof["run_id"],
            version=state.version,
            stage=proof["producer_stage"],
            producer_sha=proof["producer_sha"],
            port_config_sha256=state.port_config_sha256,
            archive_sha256="5" * 64,
            resume_input_epoch=pipeline.WINDOWS_LEGACY_RESUME_INPUT_EPOCH,
        )
        compatibility = pipeline._checkpoint_manifest_matches_state(
            manifest,
            state,
            proof,
            migration=legacy_epoch_migration,
        )
        self.assertEqual(compatibility.migration_run_id, proof["run_id"])
        manifest["resume_input_epoch"] = pipeline.WINDOWS_RESUME_INPUT_EPOCH
        with mock.patch.dict(
            pipeline.os.environ,
            {"RUNNER_OS": "Linux", "ImageOS": "ubuntu24"},
            clear=False,
        ):
            compatibility = pipeline._checkpoint_manifest_matches_state(
                manifest, state, proof
            )
            self.assertFalse(compatibility.requires_gn_refresh)
        manifest["runner_image"] = "win25-vs2026"
        manifest["runner_image_version"] = "20260824.214.3"
        with mock.patch.dict(
            pipeline.os.environ,
            {
                "RUNNER_OS": "Windows",
                "ImageOS": "win25-vs2026",
                "ImageVersion": "20260824.214.3",
            },
            clear=False,
        ):
            compatibility = pipeline._checkpoint_manifest_matches_state(
                manifest, state, proof
            )
            self.assertFalse(compatibility.requires_gn_refresh)
            manifest["runner_image_version"] = "20260825.1"
            compatibility = pipeline._checkpoint_manifest_matches_state(
                manifest, state, proof
            )
            self.assertTrue(compatibility.requires_gn_refresh)
            self.assertEqual(
                compatibility.gn_refresh_fields, ("runner_image_version",)
            )
        manifest["runner_image_version"] = "20260824.214.3"
        manifest["sdk_servicing"] = "10.0.28000.9999"
        compatibility = pipeline._checkpoint_manifest_matches_state(
            manifest, state, proof
        )
        self.assertTrue(compatibility.requires_gn_refresh)
        self.assertEqual(compatibility.gn_refresh_fields, ("sdk_servicing",))
        manifest["sdk_servicing"] = state.sdk_servicing
        manifest["windows_build_timestamp"] = state.windows_build_timestamp + 1
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError, "windows_build_timestamp"
        ):
            pipeline._checkpoint_manifest_matches_state(manifest, state, proof)
        manifest["windows_build_timestamp"] = state.windows_build_timestamp

        legacy_cipd_descriptor = "6" * 64
        manifest["windows_cipd_tools_sha256"] = legacy_cipd_descriptor
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError,
            "windows_cipd_tools_sha256",
        ):
            pipeline._checkpoint_manifest_matches_state(manifest, state, proof)
        migration = pipeline.CheckpointMigration(
            run_id=proof["run_id"],
            version=state.version,
            stage=proof["producer_stage"],
            producer_sha=proof["producer_sha"],
            port_config_sha256="4" * 64,
            archive_sha256="5" * 64,
            windows_cipd_tools_sha256=legacy_cipd_descriptor,
        )
        manifest["port_config_sha256"] = migration.port_config_sha256
        compatibility = pipeline._checkpoint_manifest_matches_state(
            manifest,
            state,
            proof,
            migration=migration,
        )
        self.assertEqual(compatibility.migration_run_id, proof["run_id"])
        manifest["visual_studio_version"] = "19.0.0"
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError,
            "cannot cross runner toolchain drift",
        ):
            pipeline._checkpoint_manifest_matches_state(
                manifest,
                state,
                proof,
                migration=migration,
            )

    def test_approved_checkpoint_migration_is_exactly_scoped(self):
        migration = pipeline._resolve_checkpoint_migration(
            "33274094424",
            version="153.0.8010.12",
            stage=1,
        )
        self.assertIsNotNone(migration)
        self.assertEqual(
            migration.archive_sha256,
            "6f124bee59ed5693db7a0477f91ad57330f990cc0f32aa43fe0e9cabb426e058",
        )
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError, "exact approved migration scope"
        ):
            pipeline._resolve_checkpoint_migration(
                "33274094424",
                version="153.0.8010.12",
                stage=2,
            )
        self.assertIsNone(
            pipeline._resolve_checkpoint_migration(
                "99999999999",
                version="153.0.8010.12",
                stage=1,
            )
        )

        stage_four = pipeline._resolve_checkpoint_migration(
            "33357533082",
            version="153.0.8010.12",
            stage=4,
        )
        self.assertIsNotNone(stage_four)
        self.assertEqual(
            stage_four.producer_sha,
            "4bc44f0ba432ca2b3eaeac40811e2533daeb2e98",
        )
        self.assertEqual(
            stage_four.archive_sha256,
            "c81f702c589404b3f4ffa6bade8db08650f6e8cade30a45b274d8e0740497ce7",
        )
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError, "exact approved migration scope"
        ):
            pipeline._resolve_checkpoint_migration(
                "33357533082",
                version="153.0.8010.12",
                stage=5,
            )

        stage_five = pipeline._resolve_checkpoint_migration(
            "33390506701",
            version="153.0.8010.12",
            stage=5,
        )
        self.assertIsNotNone(stage_five)
        self.assertEqual(
            stage_five.producer_sha,
            "cbef7e08f1abc62d05715978ee4f96a02c13163b",
        )
        self.assertEqual(
            stage_five.port_config_sha256,
            "8b1d3f5e50c730efac4325089f1afbb68ead1490335fcf4689d4ec373b06d317",
        )
        self.assertEqual(
            stage_five.archive_sha256,
            "ace1e90426e6973d8ec4dabef9f73b5e106a9652003bfd2dfcde91723429f392",
        )
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError, "exact approved migration scope"
        ):
            pipeline._resolve_checkpoint_migration(
                "33390506701",
                version="153.0.8010.12",
                stage=6,
            )

        stage_six = pipeline._resolve_checkpoint_migration(
            "33454594511",
            version="153.0.8010.12",
            stage=6,
        )
        self.assertIsNotNone(stage_six)
        self.assertEqual(
            stage_six.producer_sha,
            "b31d768fa3843489a63e6f4b375ccd77e79a85fe",
        )
        self.assertEqual(
            stage_six.port_config_sha256,
            "fec64b496706536a4e15c1b6dd8b0a72ff40aeaf9e0427994517770cace86e08",
        )
        self.assertEqual(
            stage_six.archive_sha256,
            "c0264ff9c1685648502127fb64d1472270a7021670228e6810fb62f060dd9040",
        )
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError, "exact approved migration scope"
        ):
            pipeline._resolve_checkpoint_migration(
                "33454594511",
                version="153.0.8010.12",
                stage=7,
            )

        stage_seven = pipeline._resolve_checkpoint_migration(
            "33502755381",
            version="153.0.8010.12",
            stage=7,
        )
        self.assertIsNotNone(stage_seven)
        self.assertEqual(
            stage_seven.producer_sha,
            "08d73b9dfb715ede3c05c77158bc52d8dccf6a6b",
        )
        self.assertEqual(
            stage_seven.port_config_sha256,
            "7754ab4a089b72c33a35a0686377ae343eae6e188d73d26b5c32fda6e5c9b918",
        )
        self.assertEqual(
            stage_seven.archive_sha256,
            "e066c261980fafb4ec8c086edcf93090d0ce0fbe24c8f2c08238472e7acf3dd5",
        )
        self.assertEqual(
            stage_seven.resume_input_epoch,
            pipeline.WINDOWS_LEGACY_RESUME_INPUT_EPOCH,
        )
        self.assertEqual(
            stage_seven.windows_cipd_tools_sha256,
            "66358e99eb0d8d3bdfd3f0117c8edd5098a0f2d7acd10a92b51f0223eeb38176",
        )
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError, "exact approved migration scope"
        ):
            pipeline._resolve_checkpoint_migration(
                "33502755381",
                version="153.0.8010.12",
                stage=8,
            )

        latest_stage_seven = pipeline._resolve_checkpoint_migration(
            "33525395251",
            version="153.0.8010.12",
            stage=7,
        )
        self.assertIsNotNone(latest_stage_seven)
        self.assertEqual(
            latest_stage_seven.producer_sha,
            "474bfa89b37124a42d0a42ed155230562370c821",
        )
        self.assertEqual(
            latest_stage_seven.port_config_sha256,
            "6d0d942c1bab5a7f7e7ac95c22cbe220d4939f7a27bf6d5fc53cb8fa3a2f28ba",
        )
        self.assertEqual(
            latest_stage_seven.archive_sha256,
            "bef948bd53b94674350b9db1c0b768d75b2d19dde0557367beb8cd8d526bd452",
        )
        self.assertEqual(
            latest_stage_seven.windows_cipd_tools_sha256,
            "66358e99eb0d8d3bdfd3f0117c8edd5098a0f2d7acd10a92b51f0223eeb38176",
        )
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError, "exact approved migration scope"
        ):
            pipeline._resolve_checkpoint_migration(
                "33525395251",
                version="153.0.8010.12",
                stage=8,
            )

        completed_stage_seven = pipeline._resolve_checkpoint_migration(
            "33546924031",
            version="153.0.8010.12",
            stage=7,
        )
        self.assertIsNotNone(completed_stage_seven)
        self.assertEqual(
            completed_stage_seven.producer_sha,
            "02db14a5c2771d489d2654e90e1939801554d589",
        )
        self.assertEqual(
            completed_stage_seven.port_config_sha256,
            "ac006d3c9b55c67ea7e74a07d58a6842eb1a5e6fb1ce9493de53cc186430e317",
        )
        self.assertEqual(
            completed_stage_seven.archive_sha256,
            "ef831e6deb3fda984e2c1a59574f25ba1a1dd0471d1f9ad5c003ad7b7d833733",
        )
        self.assertIsNone(completed_stage_seven.windows_cipd_tools_sha256)
        with self.assertRaisesRegex(
            pipeline.WindowsPipelineError, "exact approved migration scope"
        ):
            pipeline._resolve_checkpoint_migration(
                "33546924031",
                version="153.0.8010.12",
                stage=8,
            )

    @mock.patch.dict(pipeline.os.environ, CHECKPOINT_FIXTURE_RUNNER_ENV)
    def test_latest_stage_seven_manifest_matches_approved_migration(self):
        migration = pipeline._resolve_checkpoint_migration(
            "33525395251",
            version="153.0.8010.12",
            stage=7,
        )
        self.assertIsNotNone(migration)
        state = pipeline.PreparedState(
            schema=pipeline.PREPARED_STATE_SCHEMA,
            version="153.0.8010.12",
            source_sha256=(
                "ec0000939c222665e412c54e84ed8283a0eef179c0ce557a1b4c2ac6f4fdd963"
            ),
            chromium_commit="971a7443b0c9b0a9b2860529b33331b76077ec62",
            chromium_commit_position="refs/branch-heads/8010@{#343}",
            chromium_commit_timestamp=1_787_689_253,
            windows_build_timestamp=1_785_646_800,
            depot_tools_revision="6411ed52842756261c66b6b8ece6b53ade2570f1",
            gn_version=(
                "git_revision:e8a8e0932a5e42a99e5896aa58e3b8290f4e5b8c"
            ),
            ninja_package="infra/3pp/tools/ninja/",
            ninja_version="version:3@1.12.1.chromium.4",
            cpython3_version="version:3@3.11.9.chromium.38",
            windows_cipd_tools_sha256=(
                "1cdac2c7f2d7a1de9c23d02a25d95dc4f62535073f57934f730ed25cf7af376e"
            ),
            windows_gcs_tools_sha256=(
                "2cc44e628b57681e4c7d2faa0aa4cd87e012c96d9c7f63b868911ef5b9d4c915"
            ),
            windows_git_tools_sha256=(
                "efb6325923da887d3c3c43ecc2b8b1383529be0a55803d4f24c6d5b1fa0a4df7"
            ),
            clang_revision="llvmorg-24-init-3796-g20e97c4b-2",
            sdk_family="10.0.28000.0",
            sdk_servicing="10.0.28000.2526",
            visual_studio_year="2026",
            visual_studio_version="18.9.12112.369",
            port_config_hash_schema=pipeline.PORT_CONFIG_HASH_SCHEMA,
            port_config_sha256="f" * 64,
            checkpoint_no_progress_streak=0,
        )
        proof = {
            "producer_sha": migration.producer_sha,
            "run_id": migration.run_id,
            "run_attempt": 1,
            "producer_stage": migration.stage,
        }
        manifest = {
            "schema": pipeline.CHECKPOINT_MANIFEST_SCHEMA,
            "checkpoint_contract_version": pipeline.CHECKPOINT_CONTRACT_VERSION,
            "target_os": "win",
            "target_cpu": "x86",
            "output_root": pipeline.OUT_NAME,
            "version": state.version,
            "source_sha256": state.source_sha256,
            "chromium_commit": state.chromium_commit,
            "chromium_commit_position": state.chromium_commit_position,
            "chromium_commit_timestamp": state.chromium_commit_timestamp,
            "windows_build_timestamp": state.windows_build_timestamp,
            "depot_tools_revision": state.depot_tools_revision,
            "gn_version": state.gn_version,
            "ninja_package": state.ninja_package,
            "ninja_version": state.ninja_version,
            "cpython3_version": state.cpython3_version,
            "windows_cipd_tools_sha256": migration.windows_cipd_tools_sha256,
            "windows_gcs_tools_sha256": state.windows_gcs_tools_sha256,
            "windows_git_tools_sha256": state.windows_git_tools_sha256,
            "clang_revision": state.clang_revision,
            "sdk_family": state.sdk_family,
            "sdk_servicing": state.sdk_servicing,
            "visual_studio_year": state.visual_studio_year,
            "visual_studio_version": state.visual_studio_version,
            "runner_image": "win25-vs2026",
            "runner_image_version": "20260824.214.3",
            "resume_input_epoch": pipeline.WINDOWS_RESUME_INPUT_EPOCH,
            "port_config_hash_schema": state.port_config_hash_schema,
            "port_config_sha256": migration.port_config_sha256,
            "github_sha": proof["producer_sha"],
            "github_run_id": proof["run_id"],
            "github_run_attempt": proof["run_attempt"],
            "stage": proof["producer_stage"],
            "no_progress_streak": 0,
        }
        compatibility = pipeline._checkpoint_manifest_matches_state(
            manifest,
            state,
            proof,
            migration=migration,
        )
        self.assertEqual(compatibility.migration_run_id, "33525395251")
        self.assertFalse(compatibility.requires_gn_refresh)

        for environment_field, value, manifest_field in (
            ("ImageOS", "different-windows-image", "runner_image"),
            ("ImageVersion", "20260922.1", "runner_image_version"),
        ):
            with (
                self.subTest(runner_drift=environment_field),
                mock.patch.dict(pipeline.os.environ, {environment_field: value}),
                self.assertRaisesRegex(
                    pipeline.WindowsPipelineError,
                    f"runner toolchain drift: {manifest_field}$",
                ),
            ):
                pipeline._checkpoint_manifest_matches_state(
                    manifest, state, proof, migration=migration
                )

        completed_migration = pipeline._resolve_checkpoint_migration(
            "33546924031",
            version="153.0.8010.12",
            stage=7,
        )
        self.assertIsNotNone(completed_migration)
        completed_proof = {
            "producer_sha": completed_migration.producer_sha,
            "run_id": completed_migration.run_id,
            "run_attempt": 1,
            "producer_stage": completed_migration.stage,
        }
        manifest.update(
            {
                "windows_cipd_tools_sha256": state.windows_cipd_tools_sha256,
                "port_config_sha256": completed_migration.port_config_sha256,
                "github_sha": completed_proof["producer_sha"],
                "github_run_id": completed_proof["run_id"],
                "github_run_attempt": completed_proof["run_attempt"],
                "stage": completed_proof["producer_stage"],
            }
        )
        compatibility = pipeline._checkpoint_manifest_matches_state(
            manifest,
            state,
            completed_proof,
            migration=completed_migration,
        )
        self.assertEqual(compatibility.migration_run_id, "33546924031")
        self.assertFalse(compatibility.requires_gn_refresh)

    def test_source_declared_sdk_and_visual_studio_are_derived_not_hardcoded(self):
        vs_toolchain = """
TOOLCHAIN_HASH = 'abc'
SDK_VERSION = '10.0.28000.0'
MSVS_VERSIONS = collections.OrderedDict([
    ('2026', '18.0'),
    ('2022', '17.0'),
])
"""
        docs = "Chromium requires Visual Studio 2026 (>=18.0.0). Required SDK version 10.0.28000.2270."
        result = pipeline.parse_windows_requirements(vs_toolchain, docs)
        self.assertEqual(result.sdk_family, "10.0.28000.0")
        self.assertEqual(result.sdk_min_servicing, "10.0.28000.2270")
        self.assertEqual(result.visual_studio_year, "2026")
        self.assertEqual(result.visual_studio_min_version, "18.0")

    def test_windows_x86_source_guard_is_semantic_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp)
            files = {
                "BUILD.gn": """
is_valid_x86_target = target_os != "ios" && target_os != "mac" &&
  (target_os != "linux" || use_libfuzzer)
assert(is_valid_x86_target || target_cpu != "x86" || v8_target_cpu == "arm")
group("next") {}
""",
                "build/toolchain/win/BUILD.gn": """
if (target_cpu == "x86" || target_cpu == "x64") {
  win_toolchains("x86") { toolchain_arch = "x86" }
}
""",
                "build/vs_toolchain.py": """
SDK_VERSION = '10.0.28000.0'
MSVS_VERSIONS = collections.OrderedDict([('2026', '18.0')])
""",
                "docs/windows_build_instructions.md": "SDK version 10.0.28000.2270",
            }
            for relative, text in files.items():
                path = source / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            result = pipeline.verify_windows_x86_source_contract(source)
            self.assertEqual(result.sdk_family, "10.0.28000.0")
            (source / "BUILD.gn").write_text(
                files["BUILD.gn"].replace(
                    'target_os != "ios"', 'target_os != "win" && target_os != "ios"'
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(pipeline.WindowsPipelineError, "no longer declares"):
                pipeline.verify_windows_x86_source_contract(source)

    def test_build_failure_classification_separates_runner_from_source(self):
        with tempfile.TemporaryDirectory() as temp:
            log = pathlib.Path(temp) / "build.log"
            log.write_text("fatal error: no member named changed_upstream", encoding="utf-8")
            self.assertEqual(pipeline.classify_build_log(log), "deterministic_build")
            log.write_text("LINK : fatal error LNK1102: out of memory", encoding="utf-8")
            self.assertEqual(pipeline.classify_build_log(log), "infrastructure")
            log.write_text("The code execution cannot proceed because foo.dll was not found", encoding="utf-8")
            self.assertEqual(pipeline.classify_build_log(log), "runtime_environment")

    def test_windows_control_plane_is_independent_and_bounded(self):
        build = (ROOT / ".github/workflows/chromium-windows-i686.yml").read_text(encoding="utf-8")
        preflight = (ROOT / ".github/workflows/chromium-windows-i686-preflight.yml").read_text(encoding="utf-8")
        action = (ROOT / ".github/actions/chromium-windows-i686-stage/action.yml").read_text(encoding="utf-8")
        resolver = (ROOT / ".github/workflows/resolve-windows-i686-production-runner.yml").read_text(encoding="utf-8")
        self.assertIn("chromium-windows-i686-port-queue", build)
        self.assertNotIn("'chromium-i686-port-queue'", build)
        self.assertIn("workflow lineage SHA drift", build)
        self.assertIn("CHROMIUM_WINDOWS_I686_MAX_STAGES", build)
        self.assertIn("CHROMIUM_WINDOWS_RUNNER_RETRIES", build)
        self.assertIn("scripts/github_workflow_dispatch.py", build)
        self.assertIn("--dedupe-completed", build)
        self.assertIn("--expected-head-sha", build)
        self.assertIn("needs.build.outputs.failure_class != 'deterministic_build'", build)
        self.assertIn("--lane windows", build)
        self.assertIn("source publication", preflight)
        self.assertIn("--evidence-dir", preflight)
        self.assertIn("actions/cache/restore@55cc834", action)
        self.assertIn("prepared-source-cache-key", action)
        self.assertIn("if: ${{ always() }}", action)
        self.assertIn("out-Release_x86_win.tar.zst", action)
        self.assertIn("Preserve completed output after packaging or artifact failure", action)
        self.assertIn("windows-2025-vs2026", resolver)
        self.assertNotIn("windows-latest", resolver)

    def test_windows_release_is_independently_pe32_smoked_and_immutable(self):
        publish = (ROOT / ".github/workflows/publish-windows-i686-release.yml").read_text(encoding="utf-8")
        runtime = (ROOT / "scripts/chromium_windows_runtime.py").read_text(encoding="utf-8")
        pipeline_source = (ROOT / "scripts/chromium_windows_pipeline.py").read_text(
            encoding="utf-8"
        )
        helper = (ROOT / "scripts/github_immutable_release.py").read_text(encoding="utf-8")
        self.assertIn("validate-release-bundle", publish)
        self.assertIn("chromium_windows_runtime.py smoke", publish)
        self.assertIn("runs-on: ${{ needs.resolve_runner.outputs.label }}", publish)
        self.assertIn("github_immutable_release.py", publish)
        self.assertIn("isImmutable", helper)
        self.assertIn("refusing overwrite", helper)
        self.assertIn("PE_MACHINE_I386 = 0x014C", runtime)
        self.assertIn("PE32_OPTIONAL_MAGIC = 0x010B", runtime)
        self.assertIn("taskkill.exe", runtime)
        self.assertIn('("manifest_schema", "5")', pipeline_source)
        self.assertIn('("chromium_commit", state.chromium_commit)', pipeline_source)
        self.assertIn(
            '("windows_build_timestamp", str(state.windows_build_timestamp))',
            pipeline_source,
        )

    def test_windows_watcher_has_separate_platform_state(self):
        baseline = json.loads((ROOT / "support/baseline.json").read_text(encoding="utf-8"))
        watcher = (ROOT / ".github/workflows/watch-chromium-windows-stable.yml").read_text(encoding="utf-8")
        script = (ROOT / "scripts/chromium_stable_watcher.py").read_text(encoding="utf-8")
        self.assertEqual(baseline["windows_minimum_version"], "153.0.8010.12")
        self.assertEqual(baseline["windows_verified_builds"], [])
        self.assertIn("--lane windows", watcher)
        self.assertIn("version_platform=\"win\"", script)
        self.assertIn("chromium-windows-i686-preflight.yml", script)
        self.assertIn("windows-i686-port", script)

    def test_source_pinned_sdk_installer_includes_debugger_and_x86_features(self):
        source = (ROOT / "scripts/chromium_windows_pipeline.py").read_text(encoding="utf-8")
        self.assertIn("Microsoft.WindowsSDK.", source)
        self.assertIn("OptionId.DesktopCPPx86", source)
        self.assertIn("OptionId.WindowsDesktopDebuggers", source)
        self.assertIn("Debuggers/x86/dbghelp.dll", source)
        self.assertIn("Lib/{sdk_family}/um/x86/kernel32.lib", source)

    def test_source_gn_exposes_pinned_bytes_and_probes_depot_wrapper(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            source = root / "src"
            gn = root / "gn.exe"
            gn.write_bytes(b"pinned GN executable")
            depot = root / "depot_tools"
            python = depot / "python3.exe"
            env = {"DEPOT_TOOLS_UPDATE": "0"}
            with mock.patch.object(pipeline, "_depot_python", return_value=python), mock.patch.object(
                pipeline, "_run",
                return_value=pipeline.subprocess.CompletedProcess([], 0, "1234 (pinned)\n", ""),
            ) as run:
                pipeline.materialize_source_gn(source, gn, depot, env)
            self.assertEqual(
                (source / "buildtools/win/gn/gn.exe").read_bytes(), gn.read_bytes()
            )
            self.assertEqual(run.call_args_list, [
                mock.call([str(gn), "--version"], env=env, timeout=60, capture=True),
                mock.call(
                    [str(python), str(depot / "gn.py"), "--version"],
                    cwd=source, env=env, timeout=60, capture=True,
                ),
            ])

    def test_source_gn_rejects_corrupted_copy_before_executing_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            gn = root / "gn.exe"
            gn.write_bytes(b"pinned GN executable")
            with mock.patch.object(
                pipeline.shutil, "copy2",
                side_effect=lambda source, target: target.write_bytes(b"corrupted"),
            ), mock.patch.object(pipeline, "_run") as run:
                with self.assertRaisesRegex(pipeline.InfrastructureError, "Source-tree GN differs"):
                    pipeline.materialize_source_gn(root / "src", gn, root / "depot", {})
            run.assert_not_called()

    def test_source_gn_rejects_wrapper_version_drift_or_empty_version(self):
        for expected, actual in [("1234 (pinned)", "5678 (different)"), ("", "")]:
            with self.subTest(expected=expected, actual=actual), tempfile.TemporaryDirectory() as temp:
                root = pathlib.Path(temp)
                gn = root / "gn.exe"
                gn.write_bytes(b"pinned GN executable")
                with mock.patch.object(pipeline, "_depot_python", return_value=root / "python.exe"), mock.patch.object(
                    pipeline, "_run", side_effect=[
                        pipeline.subprocess.CompletedProcess([], 0, expected, ""),
                        pipeline.subprocess.CompletedProcess([], 0, actual, ""),
                    ],
                ):
                    with self.assertRaisesRegex(pipeline.WindowsPipelineError, "wrapper version mismatch"):
                        pipeline.materialize_source_gn(root / "src", gn, root / "depot", {})

    def test_windows_batch_tools_use_tokenized_cmd_call_without_s_requoting(self):
        source = (ROOT / "scripts/chromium_windows_pipeline.py").read_text(
            encoding="utf-8"
        )
        depot_block = source[
            source.index("def install_depot_tools(") : source.index(
                "def _depot_python(")
        ]
        tool_block = source[
            source.index("def install_source_declared_tools(") : source.index(
                "PORT_CONFIG_FILES =")
        ]
        for block in (depot_block, tool_block):
            self.assertIn('"/c",', block)
            self.assertIn('"call",', block)
            self.assertNotIn('"/s",', block)
            self.assertNotIn("f'call", block)
        self.assertIn('ninja_root = work_root / "ninja"', tool_block)
        self.assertNotIn('ninja_root = source / "third_party/ninja"', tool_block)
        self.assertIn('"infra/3pp/tools/cpython3/windows-amd64"', tool_block)
        self.assertIn('pins["cpython3_version"]', tool_block)
        self.assertIn('source / "third_party/cpython3/host"', tool_block)
        self.assertIn('target_python = cpython_target / "bin/python3"', tool_block)
        self.assertIn("shutil.copy2(target_python_exe, target_python)", tool_block)
        self.assertIn("sha256_file(target_python)", tool_block)
        self.assertIn("install_windows_gcs_tools(", tool_block)
        self.assertIn('source / "buildtools/win-format/clang-format.exe"', source)
        self.assertIn('source / "third_party/node/win/node.exe"', source)
        self.assertIn('source / "third_party/node/node_modules"', source)
        self.assertIn("install_windows_cipd_tools(", tool_block)
        self.assertIn(
            'source / "third_party/typescript/windows-amd64/src/lib/tsc.exe"',
            source,
        )
        self.assertIn(
            'source / "third_party/lzma_sdk/bin/host_platform/7za.exe"',
            source,
        )
        self.assertIn('[str(seven_zip), "i"]', source)
        self.assertIn("validate_windows_installer_archive_tool(source, env)", source)
        self.assertIn("devtools-frontend/src/third_party/esbuild/esbuild.exe", source)
        self.assertIn("devtools-frontend/src/third_party/rollup_libs", source)
        self.assertIn("scripts/deps/sync_rollup_libs.py", source)
        self.assertIn("rollup-win32-x64-msvc/package.json", source)
        self.assertIn('source / "third_party/dawn/DEPS"', source)
        self.assertIn("dawn/tools/golang/windows-amd64/bin/go.exe", source)
        self.assertIn("validate_dawn_source_generator(", source)
        self.assertIn('"GOTOOLCHAIN": "local"', source)
        self.assertIn('"--version"],', source)
        self.assertIn("install_windows_git_tools(", tool_block)
        self.assertIn('source / "third_party/gperf/bin/gperf.exe"', source)
        self.assertIn('source / "third_party/perl/perl/bin/perl.exe"', source)
        self.assertIn('rust_root / "bin/bindgen.exe"', source)
        self.assertIn('source / "third_party/llvm-libclang"', source)
        self.assertIn('"--print-revision",', source)
        self.assertIn('"validate",', source)

    def test_windows_gcs_tool_archive_extracts_regular_members_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            source = root / "src"
            destination = source / "third_party/rust-toolchain"
            destination.parent.mkdir(parents=True)
            archive = root / "tool.tar.xz"
            self._write_xz_tar(
                archive,
                [
                    ("VERSION", b"rustc fixture\n"),
                    ("bin/bindgen.exe", b"MZfixture"),
                ],
            )
            stats = pipeline._extract_gcs_tool_archive(
                archive, destination, source_root=source
            )
            self.assertEqual(stats["member_count"], 2)
            self.assertEqual((destination / "VERSION").read_bytes(), b"rustc fixture\n")
            self.assertEqual((destination / "bin/bindgen.exe").read_bytes(), b"MZfixture")

    def test_windows_installer_archive_tool_preflight_uses_declared_7zip(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            archive_script = (
                source / "chrome/tools/build/win/create_installer_archive.py"
            )
            seven_zip = source / "third_party/lzma_sdk/bin/host_platform/7za.exe"
            archive_script.parent.mkdir(parents=True)
            seven_zip.parent.mkdir(parents=True)
            archive_script.write_text("# source fixture\n", encoding="utf-8")
            seven_zip.write_bytes(b"MZfixture")
            completed = pipeline.subprocess.CompletedProcess(
                [str(seven_zip), "i"], 0, "7-Zip fixture", ""
            )
            with mock.patch.object(
                pipeline, "_run", return_value=completed
            ) as runner:
                resolved = pipeline.validate_windows_installer_archive_tool(
                    source, {"PATH": "fixture"}
                )
            self.assertEqual(resolved, seven_zip)
            runner.assert_called_once_with(
                [str(seven_zip), "i"],
                cwd=source,
                env={"PATH": "fixture"},
                timeout=120,
            )

            seven_zip.unlink()
            with self.assertRaisesRegex(
                pipeline.WindowsPipelineError, "omitted 7za.exe"
            ):
                pipeline.validate_windows_installer_archive_tool(source, {})

    def test_windows_gcs_tool_archive_rejects_traversal_and_case_aliases(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            source = root / "src"
            destination = source / "third_party/rust-toolchain"
            destination.parent.mkdir(parents=True)
            traversal = root / "traversal.tar.xz"
            self._write_xz_tar(traversal, [("../escape", b"bad")])
            with self.assertRaisesRegex(pipeline.WindowsPipelineError, "Unsafe"):
                pipeline._extract_gcs_tool_archive(
                    traversal, destination, source_root=source
                )
            self.assertFalse((root / "escape").exists())

            alias = root / "alias.tar.xz"
            self._write_xz_tar(alias, [("bin/Tool.exe", b"one"), ("bin/tool.exe", b"two")])
            with self.assertRaisesRegex(pipeline.WindowsPipelineError, "case-aliasing"):
                pipeline._extract_gcs_tool_archive(
                    alias, destination, source_root=source
                )

    def test_npm_archive_links_are_opt_in_and_materialized_after_regular_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            source = root / "src"
            source.mkdir()
            archive_path = root / "npm.tar.xz"
            with tarfile.open(archive_path, "w:xz") as archive:
                link = tarfile.TarInfo(".bin/tool")
                link.type = tarfile.SYMTYPE
                link.linkname = "../pkg/cli.js"
                archive.addfile(link)
                regular = tarfile.TarInfo("pkg/cli.js")
                regular.size = 5
                archive.addfile(regular, io.BytesIO(b"probe"))
            destination = source / "node_modules"
            with self.assertRaisesRegex(pipeline.WindowsPipelineError, "link or special"):
                pipeline._extract_gcs_tool_archive(archive_path, destination, source_root=source)
            try:
                pipeline._extract_gcs_tool_archive(archive_path, destination, source_root=source, allow_symlinks=True)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("Local account lacks symlink privilege; hosted Windows runner verifies this case")
                raise
            self.assertTrue((destination / ".bin/tool").is_symlink())
            self.assertEqual((destination / ".bin/tool").read_bytes(), b"probe")

    def test_npm_archive_rejects_external_links_without_replacing_destination(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            source = root / "src"
            source.mkdir()
            destination = source / "node_modules"
            destination.mkdir()
            (destination / "keep").write_bytes(b"untouched")
            archive_path = root / "npm.tar.xz"
            with tarfile.open(archive_path, "w:xz") as archive:
                link = tarfile.TarInfo(".bin/tool")
                link.type = tarfile.SYMTYPE
                link.linkname = "../../outside"
                archive.addfile(link)
            with self.assertRaises(pipeline.WindowsPipelineError):
                pipeline._extract_gcs_tool_archive(archive_path, destination, source_root=source, allow_symlinks=True)
            self.assertEqual((destination / "keep").read_bytes(), b"untouched")

    def test_gn_args_use_trusted_file_not_multiline_command_argument(self):
        source = (ROOT / "scripts/chromium_windows_pipeline.py").read_text(
            encoding="utf-8"
        )
        block = source[
            source.index("def _validate_configured_gn_graph(") : source.index(
                "def _read_json_object(")
        ]
        self.assertIn('args_gn.write_text(WINDOWS_GN_ARGS', block)
        self.assertIn('[str(gn), "gen", str(out)]', block)
        self.assertNotIn("--args=", block)
        self.assertIn("validate_generated_chrome_linker_timestamp(", block)
        self.assertIn("source, out, gn, env, windows_build_timestamp", block)
        self.assertIn("def reuse_restored_gn_graph(", block)
        self.assertIn('"-n", "build.ninja"', block)
        self.assertIn("refusing silent graph regeneration", block)

    def test_prepare_traverses_full_ninja_input_graph_before_dispatch(self):
        source = (ROOT / "scripts" / "chromium_windows_pipeline.py").read_text(
            encoding="utf-8"
        )
        output_parent_pos = source.index('(source / "out").mkdir')
        normalize_pos = source.index("resume_input_stats =")
        restore_pos = source.index("restore_checkpoint(checkpoint_archive")
        self.assertLess(output_parent_pos, normalize_pos)
        self.assertLess(normalize_pos, restore_pos)
        block = source[
            normalize_pos : source.index("exports = {")
        ]
        self.assertIn("normalize_windows_resume_inputs(source)", block)
        self.assertIn("reuse_restored_gn_graph(", block)
        self.assertIn("requires_gn_refresh", block)
        self.assertIn("validate_ninja_input_closure(", block)
        self.assertNotIn("discard_stdout=True", block)
        self.assertIn("ninja-input-closure.json", block)

        closure = source[
            source.index("def validate_ninja_input_closure(") : source.index(
                "def prepare_pipeline("
            )
        ]
        self.assertIn('"-n",', closure)
        self.assertIn('"-t",', closure)
        self.assertIn('"inputs",', closure)
        self.assertIn('"missingdeps",', closure)
        self.assertIn('targets = ["chrome", "mini_installer"]', closure)
        self.assertIn("progress_databases_unchanged=true", closure)

    def test_read_only_ninja_closure_preserves_progress_databases(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            out = source / "out" / pipeline.OUT_NAME
            out.mkdir(parents=True)
            (source / "a.cc").write_text("int source;\n", encoding="utf-8")
            ninja_log = out / ".ninja_log"
            ninja_deps = out / ".ninja_deps"
            ninja_log.write_text(
                "# ninja log v6\n1\t2\t3\tobj/a.obj\tdeadbeef\n",
                encoding="utf-8",
            )
            ninja_deps.write_bytes(b"exact dependency database")

            def run(command, **_kwargs):
                if "inputs" in command:
                    return pipeline.subprocess.CompletedProcess(
                        command,
                        0,
                        "../../a.cc\nobj/generated.h\n",
                        "",
                    )
                if "missingdeps" in command:
                    return pipeline.subprocess.CompletedProcess(
                        command,
                        0,
                        "Processed 156605 nodes.\n"
                        "No missing dependencies on generated files found.\n",
                        "",
                    )
                if "targets" in command:
                    return pipeline.subprocess.CompletedProcess(command, 0, "obj/generated.h: generate\nchrome: phony\nmini_installer: phony\n", "")
                self.fail(f"Unexpected Ninja closure command: {command}")

            log_before = ninja_log.read_bytes()
            deps_before = ninja_deps.read_bytes()
            with mock.patch.object(pipeline, "_run", side_effect=run) as runner:
                stats = pipeline.validate_ninja_input_closure(
                    source,
                    out,
                    pathlib.Path("ninja.exe"),
                    {},
                )

            self.assertEqual(runner.call_count, 3)
            self.assertEqual(stats["manifest_input_count"], 2)
            self.assertEqual(stats["source_inputs_checked"], 1)
            self.assertEqual(stats["dependency_nodes_processed"], 156605)
            self.assertFalse(stats["build_simulation"])
            self.assertTrue(stats["state_unchanged"])
            self.assertEqual(ninja_log.read_bytes(), log_before)
            self.assertEqual(ninja_deps.read_bytes(), deps_before)

    @unittest.skipUnless(shutil.which("ninja"), "Ninja is required for the real graph fixture")
    def test_real_ninja_closure_rejects_missing_sources_but_allows_generated_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            out = source / "out" / pipeline.OUT_NAME
            out.mkdir(parents=True)
            (source / "source file.txt").write_text("generator input", encoding="utf-8")
            (out / "build.ninja").write_text(
                "rule generate\n  command = echo SHOULD-NOT-EXECUTE\n"
                "build obj/generated$ file.h: generate ../../source$ file.txt\n"
                "build obj/Mmr_i.obj: generate ../../Mmr_i.c obj/generated$ file.h\n"
                "build chrome: phony obj/Mmr_i.obj\n"
                "build mini_installer: phony chrome\n", encoding="utf-8")
            ninja = pathlib.Path(shutil.which("ninja"))
            if ninja.name.casefold() != "ninja.exe":
                # The production helper allows Windows executable basenames.
                # A Linux fixture can exercise the same Ninja tools under that
                # name without broadening the production executable allowlist.
                fixture_ninja = pathlib.Path(temp) / "ninja.exe"
                shutil.copy2(ninja, fixture_ninja)
                ninja = fixture_ninja
            with self.assertRaisesRegex(pipeline.WindowsPipelineError, "no producer.*missing"):
                pipeline.validate_ninja_input_closure(source, out, ninja, dict(pipeline.os.environ))
            (source / "Mmr_i.c").write_text("/* interface GUIDs */\n", encoding="utf-8")
            stats = pipeline.validate_ninja_input_closure(source, out, ninja, dict(pipeline.os.environ))
            self.assertEqual(stats["source_inputs_checked"], 2)
            self.assertFalse(stats["build_simulation"])
            self.assertTrue(stats["state_unchanged"])
            self.assertFalse((out / "obj/generated file.h").exists())
            self.assertFalse((out / "obj/Mmr_i.obj").exists())

    def test_read_only_ninja_closure_rejects_progress_database_mutation(self):
        with tempfile.TemporaryDirectory() as temp:
            source = pathlib.Path(temp) / "src"
            out = source / "out" / pipeline.OUT_NAME
            out.mkdir(parents=True)
            ninja_log = out / ".ninja_log"
            ninja_log.write_bytes(b"before")

            def run(command, **_kwargs):
                ninja_log.write_bytes(b"after")
                return pipeline.subprocess.CompletedProcess(
                    command,
                    0,
                    (
                        "../../a.cc\n"
                        if "inputs" in command
                        else "Processed 1 nodes.\n"
                        "No missing dependencies on generated files found.\n"
                    ),
                    "",
                )

            with mock.patch.object(pipeline, "_run", side_effect=run):
                with self.assertRaisesRegex(
                    pipeline.WindowsPipelineError,
                    "changed a progress database",
                ):
                    pipeline.validate_ninja_input_closure(
                        source,
                        out,
                        pathlib.Path("ninja.exe"),
                        {},
                    )


if __name__ == "__main__":
    unittest.main()
