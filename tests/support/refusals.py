"""The refusal tables of the four publication programs and the exact shape of a refusal line.

Each program prints a refusal only as `<program>: refused: <code>: <text>[; <state>]...`, where
<code> and <text> come from its fixed table ({n} in the text is a number), each <state> is a phrase
from its fixed STATES table (what it read back when it refused), and an optional
` [details: healthos-<kind>-diagnostics/<time>-<pid>.log]` names its owner-only diagnostic file.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ESCAPED_APOSTROPHE = "'\"'\"'"


def _shell_block(path: Path, name: str) -> list[str]:
    text = path.read_text(encoding="utf-8")
    block = text.split(f"\n{name}='\n", 1)[1].split("\n'\n", 1)[0]
    return [line.replace(ESCAPED_APOSTROPHE, "'") for line in block.splitlines() if line]


def builder_table() -> dict[str, tuple[int, str]]:
    table = {}
    for line in _shell_block(ROOT / "scripts/github_snapshot.sh", "REFUSALS"):
        code, status, text = line.split(" ", 2)
        table[code] = (int(status), text)
    return table


def hook_table() -> dict[str, str]:
    table = {}
    for line in _shell_block(ROOT / "scripts/hooks/pre-push", "HOOK_REFUSALS"):
        code, text = line.split("|", 1)
        table[code] = text
    return table


def receipt_table() -> dict[str, str]:
    from scripts import github_snapshot_receipt

    return dict(github_snapshot_receipt.REFUSALS)


def transfer_table() -> dict[str, str]:
    from scripts import github_snapshot_transfer

    return dict(github_snapshot_transfer.REFUSALS)


def table(program: str) -> dict[str, str]:
    if program == "github_snapshot":
        return {code: text for code, (_, text) in builder_table().items()}
    if program == "pre-push":
        return hook_table()
    if program == "github_snapshot_receipt":
        return receipt_table()
    assert program == "github_snapshot_transfer", program
    return transfer_table()


DETAILS = (
    r"(?: \[details: healthos-(?:snapshot|pre-push|receipt|transfer)-diagnostics/"
    r"\d{8}T\d{6}Z-\d+\.log\])?"
)


def state_phrases(program: str) -> dict[str, str]:
    """The fixed phrases a program appends to a refusal for state it read back at that moment."""
    if program == "github_snapshot":
        path = ROOT / "scripts/github_snapshot.sh"
        if "\nSTATES='\n" not in path.read_text(encoding="utf-8"):
            return {}
        return dict(line.split(" ", 1) for line in _shell_block(path, "STATES"))
    if program == "github_snapshot_receipt":
        from scripts import github_snapshot_receipt as module
    elif program == "github_snapshot_transfer":
        from scripts import github_snapshot_transfer as module  # type: ignore[no-redef]
    else:
        return {}
    return dict(getattr(module, "STATES", {}))


def line_pattern(program: str, code: str) -> re.Pattern[str]:
    """The whole line: the fixed text with each {n} a number, fixed state phrases, details."""
    text = re.escape(table(program)[code]).replace(re.escape("{n}"), r"(\d+)")
    phrases = sorted(state_phrases(program).values(), key=len, reverse=True)
    states = "((?:; (?:" + "|".join(map(re.escape, phrases)) + "))*)" if phrases else "()"
    return re.compile(rf"{re.escape(program)}: refused: {re.escape(code)}: {text}{states}{DETAILS}")


def parse_line(program: str, code: str, line: str) -> tuple[list[int], list[str]]:
    """The numbers in a refusal line's {n} places and the STATES keys of its state phrases."""
    match = line_pattern(program, code).fullmatch(line)
    assert match, f"wrong shape: {line!r}"
    *numbers, states = match.groups()
    keys = {phrase: key for key, phrase in state_phrases(program).items()}
    phrases = "|".join(map(re.escape, sorted(keys, key=len, reverse=True)))
    found = re.findall(rf"; ({phrases})", states) if keys else []
    return [int(number) for number in numbers], [keys[phrase] for phrase in found]


def refusal_codes(program: str, stderr: str, allow: tuple[str, ...] = ()) -> list[str]:
    """The codes of the refusal lines in `stderr`; any other line fails unless `allow` matches."""
    codes = []
    known = table(program)
    for line in stderr.splitlines():
        if any(re.fullmatch(pattern, line) for pattern in allow):
            continue
        match = re.match(rf"{re.escape(program)}: refused: ([a-z0-9-]+): ", line)
        assert match, f"not a refusal line of {program}: {line!r}"
        code = match[1]
        assert code in known, f"{code} is not in the {program} table"
        parse_line(program, code, line)
        codes.append(code)
    return codes


def printed_states(program: str, stderr: str) -> list[str]:
    """The STATES keys the last refusal line of `stderr` reports."""
    line = stderr.splitlines()[-1]
    code = re.match(rf"{re.escape(program)}: refused: ([a-z0-9-]+): ", line)
    assert code, line
    return parse_line(program, code[1], line)[1]


# What `git push` adds around the hook's own lines; only for runs through `git push`.
GIT_PUSH_LINES = (r"error: failed to push some refs to .*", r"To .*", r" ! \[remote rejected\].*")


def refused(
    result: subprocess.CompletedProcess[str],
    program: str,
    *codes: str,
    status: int | None = None,
    allow: tuple[str, ...] = (),
    numbers: Sequence[int | None] | None = None,
) -> bool:
    """`result` is a refusal printing exactly `codes` (in order), with nothing on stdout.

    With `numbers` (one per code), each line's {n} places must hold exactly that number (None for
    a text without {n}).
    """
    assert result.returncode != 0, result.stdout + result.stderr
    if status is not None:
        assert result.returncode == status, (result.returncode, result.stderr)
    assert result.stdout == "", result.stdout
    found = refusal_codes(program, result.stderr, allow)
    assert found == list(codes), (found, result.stderr)
    if numbers is not None:
        assert len(numbers) == len(codes), (numbers, codes)
        lines = [
            line for line in result.stderr.splitlines() if line.startswith(f"{program}: refused: ")
        ]
        for line, code, number in zip(lines, codes, numbers, strict=True):
            values = parse_line(program, code, line)[0]
            expected = [] if number is None else [number] * len(values)
            assert values == expected and (number is None) == (not values), (line, number)
    return True
