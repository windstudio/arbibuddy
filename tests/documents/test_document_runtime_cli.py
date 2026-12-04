from __future__ import annotations

from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts.documents.public import create_delivery_set, describe_contract, render
from scripts.documents import runtime_cli
from scripts.documents.runtime_cli import main
from tests.documents.test_model_led_document_render import (
    _application_request,
    _create_archive,
    _evidence_request,
)


class DocumentRuntimeCliTests(unittest.TestCase):
    def test_runtime_check_reuses_current_environment_without_probing_other_python(self):
        with patch("scripts.runtime_identity.RuntimeIdentityModule.preflight", return_value={"verified": True}), \
             patch.object(runtime_cli, "_probe_document_python", return_value={"verified": True, "mode": "host"}) as probe:
            result = runtime_cli.check_document_runtime()
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"]["selection"], "current")
        probe.assert_called_once()

    def test_runtime_check_unavailable_returns_preparation_without_cross_platform_fallback(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "codex/arbibuddy"
            root.mkdir(parents=True)
            with patch("scripts.runtime_identity.RuntimeIdentityModule.preflight", return_value={"verified": True}), \
                 patch.object(runtime_cli, "_workbuddy_root") as discovery, \
                 patch.object(runtime_cli, "_probe_document_python", return_value=None) as probe:
                result = runtime_cli.check_document_runtime(skill_root=root)
            self.assertFalse(result["ok"])
            self.assertEqual(result["errors"][0]["code"], "document_runtime_unavailable")
            self.assertEqual(result["result"]["next_action"], "prepare_document_environment")
            self.assertEqual(Path(result["result"]["requirements_file"]), root / "requirements-documents.txt")
            discovery.assert_not_called()
            probe.assert_called_once()
            self.assertEqual(list(root.iterdir()), [])

    def test_managed_environment_paths_cannot_escape_workbuddy_root_through_parent_link(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / ".workbuddy/skills/arbibuddy"
            root.mkdir(parents=True)
            outside = Path(temp) / "outside"
            (outside / "Scripts").mkdir(parents=True)
            (outside / "Scripts/python.exe").write_bytes(b"placeholder")
            link = Path(temp) / ".workbuddy/binaries/python/envs/arbibuddy"
            link.parent.mkdir(parents=True)
            try:
                link.symlink_to(outside, target_is_directory=True)
            except OSError as error:
                code = getattr(error, "winerror", None) or error.errno
                self.skipTest(f"environment cannot create symlink: {type(error).__name__} ({code})")
            self.assertEqual((link / "Scripts/python.exe").resolve(), (outside / "Scripts/python.exe").resolve())
            self.assertEqual(runtime_cli._workbuddy_python_candidates(root, require_owned_skill=True), ())

    def test_managed_environment_rejects_a_resolved_interpreter_outside_workbuddy_root(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp).resolve()
            workbuddy = directory / ".workbuddy"
            skill_root = workbuddy / "skills/arbibuddy"
            skill_root.mkdir(parents=True)
            environments = workbuddy / "binaries/python/envs"
            primary = environments / "arbibuddy/Scripts/python.exe"
            fallback = environments / "default/Scripts/python.exe"
            outside = directory / "outside/python.exe"
            for candidate in (primary, fallback, outside):
                candidate.parent.mkdir(parents=True)
                candidate.touch()

            resolve = Path.resolve

            def resolve_candidate(path, *args, **kwargs):
                return resolve(outside if path == primary else path, *args, **kwargs)

            with patch.object(Path, "resolve", autospec=True, side_effect=resolve_candidate):
                candidates = runtime_cli._workbuddy_python_candidates(skill_root, require_owned_skill=True)
            self.assertEqual(candidates, (fallback.resolve(),))

    def test_dependency_probe_scrubs_python_paths_and_rejects_invalid_or_timed_out_receipt(self):
        with patch.object(runtime_cli.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout='{"verified":true,"mode":"unknown"}')) as run:
            self.assertIsNone(runtime_cli._probe_document_python(Path("python.exe"), Path.cwd()))
        command = run.call_args.args[0]
        self.assertEqual(command[1:5], ["-B", "-X", "utf8", "-c"])
        self.assertNotIn("PYTHONPATH", run.call_args.kwargs["env"])
        self.assertNotIn("PYTHONHOME", run.call_args.kwargs["env"])
        with patch.object(runtime_cli.subprocess, "run", side_effect=subprocess.TimeoutExpired("probe", 10)):
            self.assertIsNone(runtime_cli._probe_document_python(Path("python.exe"), Path.cwd()))

    def test_runtime_check_cli_and_describe_expose_preparation_without_creating_case(self):
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            output = StringIO()
            checked = {"contract_version": "document.runtime-check-v1", "operation": "document.runtime-check", "ok": False,
                       "result": {"next_action": "prepare_document_environment"}, "errors": [], "warnings": []}
            with redirect_stdout(output), patch.object(runtime_cli, "check_document_runtime", return_value=checked), \
                 patch.object(runtime_cli, "bootstrap_document_runtime") as bootstrap:
                code = main(["--workspace", str(workspace), "runtime-check"])
            bootstrap.assert_not_called()
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output.getvalue()), checked)
            described = StringIO()
            with redirect_stdout(described):
                self.assertEqual(main(["--workspace", str(workspace), "describe"]), 0)
            self.assertEqual(json.loads(described.getvalue())["result"]["runtime_preparation"]["operation"], "document.runtime-check")
            self.assertEqual(list(workspace.iterdir()), [])

    def test_runtime_check_selects_second_prepared_managed_environment_without_case_writes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / ".workbuddy/skills/arbibuddy"
            root.mkdir(parents=True)
            candidates = []
            for name in ("arbibuddy", "default"):
                python = Path(temp) / f".workbuddy/binaries/python/envs/{name}/Scripts/python.exe"
                python.parent.mkdir(parents=True)
                python.write_bytes(b"controlled placeholder")
                candidates.append(python)
            with patch("scripts.runtime_identity.RuntimeIdentityModule.preflight", return_value={"verified": True}), \
                 patch.object(runtime_cli, "_probe_document_python", side_effect=[None, None, {"verified": True, "mode": "host"}]) as probe:
                result = runtime_cli.check_document_runtime(skill_root=root)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["result"]["python_executable"], str(candidates[1].resolve()))
            self.assertEqual(probe.call_count, 3)
            self.assertFalse((root / ".arbibuddy").exists())

    def test_runtime_check_stops_before_probing_a_modified_installation(self):
        with patch("scripts.runtime_identity.RuntimeIdentityModule.preflight", return_value={"verified": False, "failures": ["distribution_marker_mismatch"]}), \
             patch.object(runtime_cli, "_probe_document_python") as probe:
            result = runtime_cli.check_document_runtime()
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["code"], "installed_skill_modified")
        probe.assert_not_called()

    def test_probe_uses_stdlib_mode_without_host_python_paths(self):
        completed = SimpleNamespace(
            returncode=0,
            stdout='{"python_abi":"cp313","platform_tag":"win_amd64"}',
        )
        with patch.object(runtime_cli.subprocess, "run", return_value=completed) as run:
            result = runtime_cli._probe_workbuddy_python(Path("C:/managed/python.exe"))

        self.assertEqual(
            result,
            {"python_abi": "cp313", "platform_tag": "win_amd64"},
        )
        command = run.call_args.args[0]
        self.assertEqual(command[1:3], ["-S", "-c"])
        environment = run.call_args.kwargs["env"]
        self.assertNotIn("PYTHONPATH", environment)
        self.assertNotIn("PYTHONHOME", environment)

    def test_packaged_runtime_bootstrap_reexecutes_once_into_matching_workbuddy_python(self):
        with TemporaryDirectory() as temp:
            skill_root = Path(temp) / "arbibuddy"
            runtime_root = skill_root / "workbuddy-runtime"
            runtime_root.mkdir(parents=True)
            (runtime_root / "runtime-manifest.json").write_text(
                json.dumps(
                    {
                        "python_abi": "cp999",
                        "platform_tag": "win_amd64",
                    }
                ),
                encoding="utf-8",
            )
            target = Path(temp) / "workbuddy" / "python.exe"
            target.parent.mkdir()
            target.write_bytes(b"controlled interpreter placeholder")
            argv = ["--workspace", str(Path(temp)), "describe"]

            with patch.object(
                runtime_cli,
                "_discover_workbuddy_python",
                return_value=target,
            ) as discover, patch.object(
                runtime_cli,
                "_probe_workbuddy_python",
                return_value={
                    "python_abi": "cp999",
                    "platform_tag": "win_amd64",
                },
            ) as probe, patch.object(runtime_cli.os, "execv") as execv, patch.object(
                runtime_cli.os, "environ", dict(runtime_cli.os.environ),
            ):
                runtime_cli.os.environ.pop(
                    runtime_cli.RUNTIME_BOOTSTRAP_ENV, None
                )
                self.assertTrue(
                    runtime_cli.bootstrap_document_runtime(
                        argv,
                        skill_root=skill_root,
                    )
                )

            discover.assert_called_once()
            probe.assert_called_once_with(target)
            execv.assert_called_once()
            executable, command = execv.call_args.args
            self.assertFalse(execv.call_args.kwargs)
            expected = target.resolve()
            self.assertEqual(Path(executable), expected)
            self.assertEqual(Path(command[0]), expected)
            self.assertEqual(command[1:], ["-m", "scripts.documents.runtime_cli", *argv])

    def test_packaged_runtime_bootstrap_loop_guard_fails_closed_without_restart(self):
        with TemporaryDirectory() as temp:
            skill_root = Path(temp) / "arbibuddy"
            runtime_root = skill_root / "workbuddy-runtime"
            runtime_root.mkdir(parents=True)
            (runtime_root / "runtime-manifest.json").write_text(
                json.dumps(
                    {
                        "python_abi": "cp999",
                        "platform_tag": "win_amd64",
                    }
                ),
                encoding="utf-8",
            )

            with patch.object(runtime_cli.os, "execv") as execv, patch.object(
                runtime_cli.os, "environ",
                {**runtime_cli.os.environ, runtime_cli.RUNTIME_BOOTSTRAP_ENV: "1"},
            ):
                self.assertFalse(
                    runtime_cli.bootstrap_document_runtime(
                        ["describe"],
                        skill_root=skill_root,
                    )
                )

            execv.assert_not_called()

    def test_view_returns_only_the_complete_managed_delivery_set(self):
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            _archive, case_id, revision = _create_archive(workspace)
            delivery_output = StringIO()
            with redirect_stdout(delivery_output):
                code = main(
                    [
                        "--workspace",
                        str(workspace),
                        "delivery-set",
                        "--json",
                        json.dumps(
                            {
                                "case_id": case_id,
                                "archive_revision": revision,
                                "mode": "external_final",
                                "requested_templates": [
                                    "labor-arbitration-application"
                                ],
                                "confirmation_refs": [],
                            },
                            ensure_ascii=False,
                        ),
                    ]
                )
            self.assertEqual(code, 0, delivery_output.getvalue())
            delivery = json.loads(delivery_output.getvalue())["result"]
            delivery_id = delivery["delivery_set_id"]

            application = _application_request(case_id, revision)
            application["delivery_set_id"] = delivery_id
            evidence = _evidence_request(case_id, revision)
            evidence["delivery_set_id"] = delivery_id
            self.assertTrue(render(application, workspace)["ok"])
            self.assertTrue(render(evidence, workspace)["ok"])

            output = StringIO()
            with redirect_stdout(output):
                code = main(
                    [
                        "--workspace",
                        str(workspace),
                        "view",
                        "--json",
                        json.dumps(
                            {
                                "case_id": case_id,
                                "delivery_set_id": delivery_id,
                            }
                        ),
                    ]
                )

            self.assertEqual(code, 0, output.getvalue())
            view = json.loads(output.getvalue())
            self.assertFalse(view["stopped"], view)
            self.assertEqual(view["delivery_set"]["delivery_set_id"], delivery_id)
            self.assertEqual(len(view["present_files_arguments"]["files"]), 4)

    def test_view_delivers_brief_after_arbitration_bundle_without_replacing_it(self):
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            archive, case_id, revision = _create_archive(workspace)

            def select(mode, template):
                response = create_delivery_set({
                    "case_id": case_id, "archive_revision": revision,
                    "mode": mode, "requested_templates": [template], "confirmation_refs": [],
                }, workspace)
                self.assertTrue(response["ok"], response)
                return response["result"]["delivery_set_id"]

            def view(delivery_id):
                completed = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", "-m", "scripts.documents.runtime_cli",
                     "--workspace", str(workspace), "view", "--json", json.dumps({
                         "case_id": case_id, "delivery_set_id": delivery_id,
                     })],
                    capture_output=True, encoding="utf-8", timeout=20,
                )
                self.assertTrue(completed.stdout, completed.stderr)
                return completed.returncode, json.loads(completed.stdout)

            prior_id = select("candidate", "labor-arbitration-application")
            for build_request in (_application_request, _evidence_request):
                request = build_request(case_id, revision, mode="candidate")
                response = render({**request, "delivery_set_id": prior_id}, workspace)
                self.assertTrue(response["ok"], response)

            code, prior_view = view(prior_id)
            self.assertEqual(code, 0, prior_view)
            prior_types = [item["delivery_label"] for item in prior_view["presentation_files"]]
            self.assertEqual(prior_types, ["arbitration_application"] * 2 + ["evidence_catalog"] * 2)
            output_root = Path(prior_view["presentation_files"][0]["path"]).parents[1]
            prior_files = {path: path.read_bytes() for path in output_root.glob("*/*")}

            brief_example = describe_contract("render", document_type="lawyer_case_brief")["examples"]["worked_example"]
            committed = archive.commit({
                **brief_example["commit"], "case_id": case_id, "expected_revision": revision,
            })
            self.assertTrue(committed["ok"], committed)
            revision = committed["result"]["revision"]
            new_id = select("external_final", "lawyer-case-brief")
            code, incomplete = view(new_id)
            self.assertEqual(code, 2, incomplete)
            self.assertEqual(incomplete["error_code"], "delivery_set_incomplete")
            self.assertEqual(incomplete["delivery_set"]["missing_document_types"], ["lawyer_case_brief"])
            self.assertEqual(incomplete["present_files_arguments"]["files"], [])

            record_counts = Counter()
            actual_records = {}
            for record_id in committed["result"]["generated_record_ids"]:
                prefix = record_id.split("-", 1)[0]
                record_counts[prefix] += 1
                actual_records[f"{prefix}-{record_counts[prefix]:03}"] = record_id
            request = brief_example["render_requests"][0]
            for binding in request["locked_bindings"]:
                binding["archive_record_ref"] = actual_records[binding["archive_record_ref"]]
            response = render({
                **request, "case_id": case_id, "archive_revision": revision, "delivery_set_id": new_id,
            }, workspace)
            self.assertTrue(response["ok"], response)
            self.assertEqual(response["result"]["delivery_state"], "final_ready")

            code, brief_view = view(new_id)
            self.assertEqual(code, 0, brief_view)
            self.assertEqual(brief_view["delivery_state"], "final_ready")
            self.assertEqual(brief_view["delivery_set"]["completed_document_types"], ["lawyer_case_brief"])
            self.assertEqual(brief_view["present_files_arguments"]["files"], [response["result"]["canonical_docx"]])
            self.assertEqual({path: path.read_bytes() for path in prior_files}, prior_files)

            manifest_path = next((output_root / "lawyer_case_brief").glob("*.json"))
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["delivery_set_id"] = prior_id
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            code, invalid = view(new_id)
            self.assertEqual(code, 2, invalid)
            self.assertEqual(invalid["error_code"], "invalid_model_delivery")
            self.assertIn("机器交付清单未绑定当前 delivery set", invalid["reason"])
            self.assertEqual(invalid["present_files_arguments"]["files"], [])

    def test_delivery_set_consumes_managed_runtime_input(self):
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            _archive, case_id, revision = _create_archive(workspace)
            input_path = workspace / ".arbibuddy" / "runtime-input" / "delivery.json"
            input_path.parent.mkdir(parents=True, exist_ok=True)
            input_path.write_text(
                json.dumps(
                    {
                        "case_id": case_id,
                        "archive_revision": revision,
                        "mode": "candidate",
                        "requested_templates": ["employment-obligation-demand-letter"],
                        "confirmation_refs": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            output = StringIO()

            with redirect_stdout(output):
                code = main(
                    [
                        "--workspace",
                        str(workspace),
                        "delivery-set",
                        "--input",
                        str(input_path),
                    ]
                )

            self.assertEqual(code, 0, output.getvalue())
            self.assertFalse(input_path.exists())
            result = json.loads(output.getvalue())
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["contract_version"], "document.delivery-set-v1")

    def test_runtime_input_outside_managed_directory_is_not_read_or_deleted(self):
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            _archive, case_id, revision = _create_archive(workspace)
            input_path = workspace / "render-requests" / "delivery.json"
            input_path.parent.mkdir()
            input_path.write_text(
                json.dumps(
                    {
                        "case_id": case_id,
                        "archive_revision": revision,
                        "mode": "candidate",
                        "requested_templates": ["employment-obligation-demand-letter"],
                        "confirmation_refs": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            output = StringIO()

            with redirect_stdout(output):
                code = main(
                    [
                        "--workspace",
                        str(workspace),
                        "delivery-set",
                        "--input",
                        str(input_path),
                    ]
                )

            self.assertEqual(code, 2)
            self.assertTrue(input_path.exists())
            result = json.loads(output.getvalue())
            self.assertFalse(result["ok"])
            self.assertEqual(result["errors"][0]["code"], "invalid_runtime_input_path")


if __name__ == "__main__":
    unittest.main()
