#!/usr/bin/env python3
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib import error, request


EVALS = Path(__file__).resolve().parent
DEFAULT_CASES = EVALS / "cases" / "blindspot_trigger.json"
API_MODEL = "claude-sonnet-4-6"


class EvalError(Exception):
    pass


def load_cases(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("skill"), str):
        raise EvalError("The case file needs a skill name.")
    name = data["skill"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name):
        raise EvalError("Use a lowercase skill name with only letters, digits and hyphens.")
    cases = []
    seen = set()
    for field, expected in (("should_trigger", True), ("should_not_trigger", False)):
        group = data.get(field)
        if not isinstance(group, list) or not group:
            raise EvalError(f"{field} must be a non-empty list.")
        for case in group:
            if not isinstance(case, dict) or any(
                not isinstance(case.get(key), str) or not case[key].strip()
                for key in ("id", "query", "rationale")
            ):
                raise EvalError(f"Each {field} case needs an id, query and rationale.")
            if case.get("expected") is not expected:
                raise EvalError(f"Expected must be {str(expected).lower()} in {field}.")
            if case["id"] in seen:
                raise EvalError("Case IDs must be unique.")
            seen.add(case["id"])
            cases.append(case)
    return name, cases


def fold_scalar(lines, folded):
    pieces = []
    previous = None
    for index, line in enumerate(lines):
        if not line:
            continue
        if previous is None:
            pieces.append("\n" * index)
        else:
            gap = index - previous
            more_indented = line[0].isspace() or lines[previous][0].isspace()
            if folded and not more_indented:
                pieces.append(" " if gap == 1 else "\n" * (gap - 1))
            else:
                pieces.append("\n" * gap)
        pieces.append(line)
        previous = index
    pieces.append("\n" * (len(lines) if previous is None else len(lines) - previous))
    return "".join(pieces)


def block_description(indicator, lines):
    explicit = next((int(ch) for ch in indicator[1:] if ch.isdigit()), None)
    first = next((line for line in lines if line.strip()), "")
    indent = explicit or len(first) - len(first.lstrip(" "))
    if any(line.strip() and not line.startswith(" " * indent) for line in lines):
        raise EvalError("Invalid indentation in the SKILL.md description.")
    value = fold_scalar([line[indent:] for line in lines], folded=indicator.startswith(">"))
    if "+" in indicator:
        return value
    trimmed = value.rstrip("\n")
    return trimmed + "\n" if trimmed and "-" not in indicator else trimmed


def strip_yaml_comment(value):
    return re.split(r"(?:^|\s+)#", value, maxsplit=1)[0].strip()


def description_scalar(value, lines):
    if value.startswith(("'", '"')):
        pattern = r"'((?:[^']|'')*)'" if value.startswith("'") else r'"(?:[^"\\]|\\.)*"'
        match = re.match(pattern, value)
        if not match or not re.fullmatch(r"(?:\s+#.*)?", value[match.end():]):
            raise EvalError("Invalid quoted SKILL.md description.")
        if value.startswith("'"):
            return match[1].replace("''", "'")
        return json.loads(match[0])
    value = strip_yaml_comment(value)
    if re.fullmatch(r"[|>](?:[1-9][+-]?|[+-][1-9]?|)", value):
        return block_description(value, lines)
    continuation = [strip_yaml_comment(line) for line in lines]
    return fold_scalar([value] + continuation, folded=True).strip()


def read_description(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise EvalError("SKILL.md needs YAML front matter for the API description proxy.")
    header = lines[1:lines.index("---", 1)]
    for i, line in enumerate(header):
        if line.startswith("description:"):
            continuation = []
            for part in header[i + 1:]:
                if part.strip() and not part.startswith(" "):
                    break
                continuation.append(part)
            value = description_scalar(line.partition(":")[2].strip(), continuation)
            if value.strip():
                return value
            break
    raise EvalError("SKILL.md needs a non-empty front matter description.")


def skill_call(content, name):
    if not isinstance(content, list):
        raise EvalError("Invalid model response.")
    for block in content:
        if not isinstance(block, dict):
            raise EvalError("Invalid model response.")
        if block.get("type") == "tool_use" and block.get("name") == "Skill":
            args = block.get("input")
            if isinstance(args, dict) and args.get("skill") == name:
                return True
    return False


def cli_trigger(trace, name):
    triggered = False
    result = None
    for line in trace.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            raise EvalError("Invalid Claude Code stream output.") from None
        if not isinstance(event, dict):
            raise EvalError("Invalid Claude Code stream output.")
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "system" and event.get("subtype") == "init":
            skills = event.get("skills")
            if isinstance(skills, list) and name not in skills:
                raise EvalError("Claude Code did not advertise the target skill.")
        elif event.get("type") == "assistant":
            message = event.get("message")
            if not isinstance(message, dict) or event.get("error") or message.get("error"):
                raise EvalError("Claude Code returned an assistant error.")
            triggered |= skill_call(message.get("content"), name)
    if result is None or result.get("is_error") is not False or result.get("subtype") != "success":
        raise EvalError("Claude Code did not finish successfully.")
    return triggered


def run_cli(executable, project, name, model, timeout, query):
    command = [
        executable, "--print", "--output-format", "stream-json", "--verbose",
        "--setting-sources", "user,project", "--settings", '{"disableAllHooks":true}',
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--tools", "Skill", "--allowedTools", "Skill",
        "--permission-mode", "dontAsk", "--no-session-persistence",
    ]
    if model:
        command += ["--model", model]
    env = os.environ.copy()
    env.pop("CLAUDE_CODE_SIMPLE", None)
    try:
        result = subprocess.run(command, input=query, cwd=project, env=env, timeout=timeout,
                                capture_output=True, encoding="utf-8", errors="replace")
        if result.returncode:
            raise EvalError("Claude Code exited unsuccessfully; check CLI version and local authentication.")
        return cli_trigger(result.stdout, name)
    except subprocess.TimeoutExpired:
        raise EvalError("Claude Code timed out.") from None
    except OSError:
        raise EvalError("Could not start Claude Code.") from None


def reject_personal_skill(name):
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    config = Path(override).expanduser() if override else Path.home() / ".claude"
    if (config / "skills" / name).is_dir():
        location = "$CLAUDE_CONFIG_DIR" if override else "~/.claude"
        raise EvalError(f"A personal skill at {location}/skills/{name}/ can shadow the test copy. "
                        "Move it aside before running the CLI eval.")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def run_api(key, name, description, model, timeout, query):
    payload = {
        "model": model,
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": query}],
        "tools": [{
            "name": "Skill",
            "description": f"Invoke the {name} skill when applicable. {description}",
            "input_schema": {
                "type": "object",
                "properties": {"skill": {"type": "string", "enum": [name]}},
                "required": ["skill"],
            },
        }],
        "tool_choice": {"type": "auto"},
    }
    req = request.Request("https://api.anthropic.com/v1/messages", json.dumps(payload).encode("utf-8"),
                          {"x-api-key": key, "anthropic-version": "2023-06-01",
                           "content-type": "application/json"})
    try:
        with request.build_opener(NoRedirect()).open(req, timeout=timeout) as response:
            message = json.load(response)
    except error.HTTPError as exc:
        if exc.code in (401, 403):
            raise EvalError(f"Anthropic API authentication/permission error (HTTP {exc.code}).") from None
        raise EvalError(f"Anthropic API HTTP error ({exc.code}).") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise EvalError("Anthropic API connection, timeout or response error.") from None
    if not isinstance(message, dict) or message.get("type") != "message":
        raise EvalError("Invalid Anthropic API response.")
    triggered = skill_call(message.get("content"), name)
    if message.get("stop_reason") not in ("end_turn", "tool_use"):
        raise EvalError("Anthropic API did not finish a tool-selection turn.")
    return triggered


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def score(cases, run_results):
    counts = dict(tp=0, fp=0, tn=0, fn=0, errors=0)
    rows = []
    for case, runs in zip(cases, run_results):
        expected = case["expected"]
        hits = sum(run["outcome"] == "trigger" for run in runs)
        misses = sum(run["outcome"] == "no_trigger" for run in runs)
        errors = len(runs) - hits - misses
        counts["tp" if expected else "fp"] += hits
        counts["fn" if expected else "tn"] += misses
        counts["errors"] += errors
        valid = hits + misses
        correct = hits if expected else misses
        rows.append(dict(id=case["id"], expected=expected, runs=runs, errors=errors,
                         trigger_rate=ratio(hits, valid),
                         status=("pass" if correct * 2 > valid else "fail") if valid else "error"))
    tp, fp, tn, fn = (counts[key] for key in ("tp", "fp", "tn", "fn"))
    summary = dict(counts, precision=ratio(tp, tp + fp), recall=ratio(tp, tp + fn),
                   accuracy=ratio(tp + tn, tp + fp + tn + fn))
    return dict(cases=rows, summary=summary)


def dry_run(name, cases):
    positive = next(case for case in cases if case["expected"])
    negative = next(case for case in cases if not case["expected"])
    hit = {"outcome": "trigger"}
    miss = {"outcome": "no_trigger"}
    err = {"outcome": "error"}
    result = score([positive, negative], [[hit, hit, miss, err], [hit, miss, err, err]])
    expected_summary = dict(tp=2, fp=1, tn=1, fn=1, errors=3,
                            precision=2 / 3, recall=2 / 3, accuracy=3 / 5)
    rows = result["cases"]
    errors_only = score([positive], [[err]])["cases"][0]
    if (result["summary"] != expected_summary
            or [(row["status"], row["trigger_rate"]) for row in rows] != [("pass", 2 / 3), ("fail", 0.5)]
            or (errors_only["status"], errors_only["trigger_rate"]) != ("error", None)):
        raise EvalError("Offline scoring self-test failed.")
    positives = sum(case["expected"] for case in cases)
    print(f"{name}: validated {len(cases)} cases ({positives} should trigger, "
          f"{len(cases) - positives} should not trigger). Offline scoring self-test passed.")


def evaluate(cases, repetitions, run):
    results = []
    for case in cases:
        runs = []
        for _ in range(repetitions):
            try:
                triggered = run(case["query"])
                runs.append({"outcome": "trigger" if triggered else "no_trigger"})
            except EvalError as exc:
                runs.append({"outcome": "error", "error": str(exc)})
        results.append(runs)
    return score(cases, results)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Evaluate a local skill's trigger behavior.")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES, help="JSON case file")
    parser.add_argument("--skill-dir", type=Path, help="local folder containing the skill's SKILL.md")
    parser.add_argument("--backend", choices=("cli", "api"), help="defaults to CLI if installed")
    parser.add_argument("--runs", type=int, default=1, help="repetitions per case (default: 1)")
    parser.add_argument("--timeout", type=int, default=120, help="seconds per invocation (default: 120)")
    parser.add_argument("--model", help=f"Claude model override (API default: {API_MODEL})")
    parser.add_argument("--out", type=Path, help="save results JSON in addition to printing it")
    parser.add_argument("--dry-run", action="store_true", help="validate cases and scoring without credentials")
    args = parser.parse_args(argv)
    if args.runs < 1 or args.timeout < 1:
        parser.error("--runs and --timeout must be positive integers.")
    try:
        name, cases = load_cases(args.cases)
        if args.dry_run:
            dry_run(name, cases)
            return 0

        source = args.skill_dir or EVALS.parent / "skills" / name
        skill_doc = source / "SKILL.md"
        if not skill_doc.is_file():
            raise EvalError("SKILL.md not found; point --skill-dir to your local copy of the selected skill.")
        executable = shutil.which("claude")
        backend = args.backend or ("cli" if executable else "api")
        if backend == "cli":
            if not executable:
                raise EvalError("Claude Code CLI not found on PATH; install it or use --backend api.")
            reject_personal_skill(name)
            model = args.model
            with tempfile.TemporaryDirectory(prefix="trigger-eval-") as project:
                shutil.copytree(source, Path(project) / ".claude" / "skills" / name)
                report = evaluate(cases, args.runs, lambda query: run_cli(
                    str(Path(executable).resolve()), project, name, model, args.timeout, query))
        else:
            key = os.environ.get("ANTHROPIC_API_KEY", "")
            if not key.strip():
                raise EvalError("Set ANTHROPIC_API_KEY in your local environment for the API backend.")
            model = args.model or API_MODEL
            description = read_description(skill_doc)
            report = evaluate(cases, args.runs, lambda query: run_api(
                key, name, description, model, args.timeout, query))
        report.update(skill=name, backend=backend, measurement=(
            "skill_tool_call" if backend == "cli" else "description_proxy"), model=model)
        output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            args.out.write_text(output, encoding="utf-8")
        sys.stdout.write(output)
        if report["summary"]["errors"]:
            return 2
        return int(any(row["status"] != "pass" for row in report["cases"]))
    except EvalError as exc:
        print(f"Error: {exc}", file=sys.stderr)
    except ValueError:
        print("Error: invalid JSON or UTF-8 in an input file.", file=sys.stderr)
    except OSError:
        print("Error: could not read input, stage the skill, or write results.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
