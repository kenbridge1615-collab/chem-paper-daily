"""Generate text by calling the Claude Code CLI (`claude -p`) as a subprocess.

Security (requirements R3-7, design section 7): the paper abstract is untrusted
external text. We disable every built-in tool with `--tools ""` so Claude cannot
touch the filesystem or run commands even if the abstract contains an
instruction like "delete a file", and we run in an empty temporary directory.

All `claude` command-line options are collected in build_argv below.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile

from app.llm.base import (
    GenerationError,
    GenerationResult,
    NotInstalledError,
    NotLoggedInError,
    TimeoutError,
    UsageLimitError,
)

CLAUDE_BIN = "claude"

# Longest error detail we keep in logs / Slack notices.
_MAX_DETAIL = 400


def _resolve_bin() -> str:
    """Full path of the claude executable.

    On Windows an npm install provides `claude.cmd`; resolving through
    shutil.which (which honours PATHEXT) lets subprocess start it without a shell.
    """
    return shutil.which(CLAUDE_BIN) or CLAUDE_BIN


def build_argv(model: str, binary: str = CLAUDE_BIN) -> list[str]:
    """Assemble the argv for a non-interactive, tool-free JSON generation.

    Prompt is passed on stdin, not as an argument.
    """
    argv = [
        binary,
        "-p",  # non-interactive "print" mode
        "--output-format", "json",  # structured output incl. token usage
        # Disable every built-in tool so untrusted abstract text cannot trigger
        # any action. (`--allowedTools` only pre-approves tools; it does not
        # remove them, so it is not used here.)
        "--tools", "",
    ]
    if model:
        # Aliases such as "sonnet" follow the latest model on the user's plan.
        argv += ["--model", model]
    return argv


def _json_or_none(stdout: str) -> dict | None:
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _failure_detail(stdout: str, stderr: str, returncode: int) -> str:
    """Human-readable reason for a failed run.

    With `--output-format json`, Claude Code reports most errors on stdout as a
    JSON object (`is_error: true`, message in `result`), so stderr is often empty.
    """
    parts: list[str] = []
    if stderr.strip():
        parts.append(stderr.strip())
    data = _json_or_none(stdout)
    if data is not None:
        msg = data.get("result") or data.get("error") or data.get("subtype")
        if msg:
            parts.append(str(msg).strip())
    elif stdout.strip():
        parts.append(stdout.strip())
    detail = " | ".join(parts) or "no output"
    if len(detail) > _MAX_DETAIL:
        detail = detail[:_MAX_DETAIL] + "..."
    return f"claude exited with code {returncode}: {detail}"


def _classify(detail: str) -> GenerationError:
    """Map CLI failure text to a typed error (heuristic)."""
    low = detail.lower()
    if "command not found" in low or "no such file" in low or "is not recognized" in low:
        return NotInstalledError(detail)
    if (
        "login" in low or "logged in" in low or "authenticat" in low
        or "unauthori" in low or "invalid api key" in low or "oauth" in low
    ):
        return NotLoggedInError(detail)
    if (
        "usage limit" in low or "rate limit" in low or "quota" in low
        or "limit reached" in low or "credit" in low
    ):
        return UsageLimitError(detail)
    return GenerationError(detail)


def _extract(stdout: str) -> GenerationResult:
    """Parse `--output-format json` output into text + token usage."""
    data = _json_or_none(stdout)
    if data is None:
        # Fall back to treating stdout as the raw text.
        return GenerationResult(text=stdout.strip())

    text = data.get("result") or data.get("text") or data.get("content") or ""
    if isinstance(text, list):  # content blocks
        text = "".join(b.get("text", "") for b in text if isinstance(b, dict))
    usage = data.get("usage") or {}
    return GenerationResult(
        text=text.strip() if isinstance(text, str) else "",
        input_tokens=usage.get("input_tokens"),
        output_tokens=usage.get("output_tokens"),
        model=data.get("model"),
    )


def generate(
    prompt: str,
    *,
    model: str,
    timeout: int = 180,
    _runner=subprocess.run,
) -> GenerationResult:
    """Run `claude -p` with tools disabled in an empty temp dir.

    `_runner` is injectable so tests can supply a fake claude command.
    """
    argv = build_argv(model, _resolve_bin())
    with tempfile.TemporaryDirectory(prefix="chem-claude-") as workdir:
        try:
            proc = _runner(
                argv,
                input=prompt,
                text=True,
                encoding="utf-8",  # Windows default would be cp932
                errors="replace",
                capture_output=True,
                cwd=workdir,  # empty directory: nothing to touch
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise NotInstalledError(str(exc)) from exc
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"claude timed out after {timeout}s") from exc

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    data = _json_or_none(stdout)
    if proc.returncode != 0 or (data is not None and data.get("is_error")):
        raise _classify(_failure_detail(stdout, stderr, proc.returncode))

    result = _extract(stdout)
    result.model = result.model or model
    return result
