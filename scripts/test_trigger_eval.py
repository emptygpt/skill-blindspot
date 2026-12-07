import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from evals import run_trigger_eval as runner


def assistant(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks)}}


def skill_use(name):
    return {"type": "tool_use", "name": "Skill", "input": {"skill": name}}


def trace(*events):
    return "\n".join(json.dumps(event) for event in events)


SUCCESS = {"type": "result", "subtype": "success", "is_error": False}


class TriggerEvalTests(unittest.TestCase):
    def test_api_description_reads_plain_quoted_and_block_yaml_scalars(self):
        cases = [
            ("Audit missing stages.\n  Use for workflow gaps.\n\n  Also re-check edits.",
             "Audit missing stages. Use for workflow gaps.\nAlso re-check edits."),
            ("Audit workflow#stages # ignore", "Audit workflow#stages"),
            ("'Check the author''s #tags' # ignore", "Check the author's #tags"),
            ('"Check \\"gaps\\" and #tags" # ignore', 'Check "gaps" and #tags'),
            ("| # literal\n  First line.\n    Deeper.\n  Last line.\n",
             "First line.\n  Deeper.\nLast line.\n"),
            (">- # folded\n  First line.\n  Second line.\n\n    Keep indentation.\n  Last line.",
             "First line. Second line.\n\n  Keep indentation.\nLast line."),
            (">+2\n  First line.\n\n  New paragraph.\n\n",
             "First line.\nNew paragraph.\n\n\n"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            skill_doc = Path(directory) / "SKILL.md"
            for scalar, expected in cases:
                with self.subTest(scalar=scalar):
                    skill_doc.write_text(
                        f"---\nname: example\ndescription: {scalar}\nmetadata:\n  version: 1\n---\nBody",
                        encoding="utf-8")
                    self.assertEqual(runner.read_description(skill_doc), expected)

    def test_offline_cases_do_not_require_backends_or_skill_checkouts(self):
        case_files = [runner.DEFAULT_CASES, runner.EVALS / "cases" / "skill_creator_tdd_trigger.json"]
        for path in case_files:
            with self.subTest(path=path), contextlib.redirect_stdout(io.StringIO()) as output:
                with patch.object(runner.shutil, "which", side_effect=AssertionError("CLI discovery")):
                    self.assertEqual(runner.main(["--dry-run", "--cases", str(path)]), 0)
                self.assertIn("Offline scoring self-test passed.", output.getvalue())

    def test_cli_only_counts_the_target_skill_tool_call(self):
        text = assistant({"type": "text", "text": "I'll use blindspot."})
        other = assistant(skill_use("some-other-skill"))
        self.assertFalse(runner.cli_trigger(trace(text, other, SUCCESS), "blindspot"))
        hit = assistant(skill_use("blindspot"))
        self.assertTrue(runner.cli_trigger(trace(text, hit, SUCCESS), "blindspot"))
        for failed in (trace(hit), trace(hit, dict(SUCCESS, is_error=True))):
            with self.assertRaises(runner.EvalError):
                runner.cli_trigger(failed, "blindspot")
        init = {"type": "system", "subtype": "init", "skills": ["some-other-skill"]}
        with self.assertRaisesRegex(runner.EvalError, "did not advertise"):
            runner.cli_trigger(trace(init, SUCCESS), "blindspot")

    def test_cli_stages_the_selected_local_skill_and_scores_timeouts_as_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            local_skill = Path(directory) / "local-skill"
            local_skill.mkdir()
            (local_skill / "SKILL.md").write_text("local skill fixture", encoding="utf-8")
            result_file = Path(directory) / "results.json"
            selected = "skill-creator-tdd"

            def fake_cli(command, **kwargs):
                staged = Path(kwargs["cwd"]) / ".claude" / "skills" / selected / "SKILL.md"
                self.assertEqual(staged.read_text(encoding="utf-8"), "local skill fixture")
                self.assertIn("stream-json", command)
                self.assertEqual(command[command.index("--setting-sources") + 1], "user,project")
                if "meeting-recap" in kwargs["input"]:
                    raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                return subprocess.CompletedProcess(command, 0, stdout=trace(SUCCESS))

            cases = runner.EVALS / "cases" / "skill_creator_tdd_trigger.json"
            with patch.object(runner.shutil, "which", return_value="/local/claude"), \
                    patch.object(runner.subprocess, "run", side_effect=fake_cli), \
                    patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": directory}), \
                    contextlib.redirect_stdout(io.StringIO()):
                status = runner.main(["--cases", str(cases), "--skill-dir", str(local_skill),
                                      "--out", str(result_file)])
            self.assertEqual(status, 2)
            report = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(report["measurement"], "skill_tool_call")
            self.assertEqual(report["summary"]["errors"], 1)
            self.assertEqual(report["cases"][0]["runs"],
                             [{"outcome": "error", "error": "Claude Code timed out."}])
            self.assertIsNone(report["cases"][0]["trigger_rate"])

    def test_cli_rejects_a_personal_skill_before_running_a_trial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [("", root / ".claude"), (str(root / "profile"), root / "profile")]
            for config_env, config in paths:
                with self.subTest(config=config):
                    (config / "skills" / "blindspot").mkdir(parents=True)
                    with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": config_env}), \
                            patch.object(runner.Path, "home", return_value=root), \
                            patch.object(runner.shutil, "which", return_value="/local/claude"), \
                            patch.object(runner.subprocess, "run") as run, \
                            contextlib.redirect_stderr(io.StringIO()) as output:
                        self.assertEqual(runner.main(["--backend", "cli"]), 2)
                    run.assert_not_called()
                    self.assertIn("/skills/blindspot/ can shadow the test copy", output.getvalue())
                    self.assertIn("Move it aside", output.getvalue())

    def test_api_uses_description_and_a_tool_call_not_generated_text(self):
        messages = [
            {"type": "message", "stop_reason": "end_turn",
             "content": [{"type": "text", "text": "I picked blindspot."}]},
            {"type": "message", "stop_reason": "tool_use", "content": [skill_use("blindspot")]},
        ]
        with patch.object(runner.request, "build_opener") as opener:
            send = opener.return_value.open
            send.side_effect = [io.BytesIO(json.dumps(msg).encode("utf-8")) for msg in messages]
            args = ("local-fake-key", "blindspot", "Check for missing stages", "local-model", 3, "Audit it")
            self.assertFalse(runner.run_api(*args))
            self.assertTrue(runner.run_api(*args))
            req = send.call_args.args[0]
            payload = json.loads(req.data)
            self.assertEqual(payload["tool_choice"], {"type": "auto"})
            self.assertIn("Check for missing stages", payload["tools"][0]["description"])
            self.assertEqual(payload["messages"], [{"role": "user", "content": "Audit it"}])
            self.assertNotIn("local-fake-key", req.data.decode("utf-8"))
            send.side_effect = HTTPError(req.full_url, 401, "local-fake-key", {}, None)
            with self.assertRaisesRegex(runner.EvalError, "^Anthropic API authentication/permission error"):
                runner.run_api(*args)

    def test_api_without_local_key_fails_before_sending_requests(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}), \
                patch.object(runner.request, "build_opener", side_effect=AssertionError("network")), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(runner.main(["--backend", "api"]), 2)
        self.assertIn("Set ANTHROPIC_API_KEY in your local environment", output.getvalue())

    def test_api_response_read_and_decode_errors_are_recorded_per_trial(self):
        broken_read = io.BytesIO()
        with patch.object(broken_read, "read", side_effect=http.client.IncompleteRead(b"partial")), \
                patch.object(runner.request, "build_opener") as opener:
            opener.return_value.open.side_effect = [
                broken_read,
                io.BytesIO(b"\xff"),
                io.BytesIO(b'{"type":"message","stop_reason":"end_turn","content":[]}'),
            ]
            cases = [{"id": "example", "query": "Example", "expected": False}]
            report = runner.evaluate(cases, 3, lambda query: runner.run_api(
                "local-fake-key", "blindspot", "Audit", "local-model", 3, query))
        self.assertEqual([run["outcome"] for run in report["cases"][0]["runs"]],
                         ["error", "error", "no_trigger"])
        self.assertEqual(report["summary"]["errors"], 2)
        self.assertEqual(report["summary"]["tn"], 1)


if __name__ == "__main__":
    unittest.main()
