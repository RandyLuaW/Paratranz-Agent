"""Check the portable Agent skill without executing its command recipes."""

import re
import shlex
from pathlib import Path

import pytest
from typer.main import get_command

from paratranz_agent.cli import app

SKILL_DIR = Path(__file__).resolve().parents[1] / "docs" / "agent-skill"
SKILL_FILES = (
    "SKILL.md",
    "references/workflows.md",
    "references/contracts-and-recovery.md",
)
SCENARIOS = (
    "Verify configuration and exact strings",
    "Extract and sync source files",
    "Translate blank strings and preview scoped review",
    "Revise existing translations",
    "Resolve the blocked queue",
    "Write back and inspect the report",
)


def _read(name: str) -> str:
    return (SKILL_DIR / name).read_text(encoding="utf-8")


def _recipe_lines() -> list[str]:
    fenced = re.findall(
        r"^```text\n(.*?)^```$", _read(SKILL_FILES[1]), re.MULTILINE | re.DOTALL
    )
    return [
        line
        for block in fenced
        for line in block.splitlines()
        if line.startswith("ptz ")
    ]


def test_skill_structure_and_relative_links():
    skill, workflows, recovery = (_read(name) for name in SKILL_FILES)
    assert re.match(
        r"\A---\nname: paratranz-agent\ndescription: \S[^\n]+\n---\n", skill
    )
    for heading in ("Responsibilities", "Safety boundaries", "Choose a workflow"):
        assert f"## {heading}\n" in skill
    assert tuple(re.findall(r"^## \d+\. (.+)$", workflows, re.MULTILINE)) == SCENARIOS
    assert "## Decide how to resume an interrupted write" in recovery
    for code in (0, 1, 2):
        assert f"| {code} |" in recovery

    expected = {SKILL_DIR / name for name in SKILL_FILES}
    entry_links = re.findall(r"\]\(([^)]+)\)", skill)
    assert set(entry_links) == set(SKILL_FILES[1:])
    for name in SKILL_FILES:
        source = SKILL_DIR / name
        for link in re.findall(r"\]\(([^)]+)\)", _read(name)):
            target = Path(link)
            assert not target.is_absolute(), link
            resolved = (source.parent / target).resolve()
            assert resolved in expected and resolved.is_file(), (name, link)


@pytest.mark.parametrize("name", SKILL_FILES)
def test_skill_examples_contain_no_local_paths_project_numbers_or_credentials(name):
    contents = _read(name)
    sensitive = {
        "drive path or file URL": r"\b[A-Z]:[\\/]|\bfile://",
        "home path or UNC share": r"(?<![\w/])(?:/(?:home|Users|mnt|root)/|\\\\[\w.-]+\\)",
        "literal project number": r"(?<![\w.])\d{4,}(?![\w.])",
        "credential assignment": (
            r"""\b(?:api[_ -]?key|access[_ -]?token|token|password)\s*["']?\s*[:=]"""
            r"""\s*["']?[\w-]{8,}"""
        ),
        "credential header or prefixed key": (
            r"\bBearer\s+[\w.-]{8,}|\b(?:sk-|ghp_|github_pat_)[\w-]{10,}"
        ),
    }
    for label, pattern in sensitive.items():
        assert not re.search(pattern, contents, re.IGNORECASE), (
            f"{name} contains a {label}"
        )


def test_recipes_include_required_scope_and_separate_write_authorization():
    recipes = _recipe_lines()
    assert any(line.startswith("ptz review --file ") for line in recipes)
    assert any(line.startswith("ptz revise scan-terms ") for line in recipes)
    arguments = [shlex.split(line) for line in recipes]
    assert all("--json" in args for args in arguments)
    previews = {
        tuple(arg for arg in args if arg != "--dry-run")
        for args in arguments
        if "--yes" not in args
    }
    for line, args in zip(recipes, arguments, strict=True):
        if "--yes" not in args:
            continue
        # A preview may omit output paths and extractor subprocess consent.
        preview = [arg for arg in args if arg not in {"--yes", "--accept-risk"}]
        without_out = preview.copy()
        if "--out" in without_out:
            index = without_out.index("--out")
            del without_out[index : index + 2]
        assert tuple(preview) in previews or tuple(without_out) in previews, (
            f"No matching preview for {line}"
        )


@pytest.mark.parametrize("line", _recipe_lines())
def test_recipe_matches_registered_cli(line):
    command = get_command(app)
    tokens = iter(shlex.split(line)[1:])
    for token in tokens:
        assert token in command.commands, f"Unregistered command {token!r} in {line}"
        command = command.commands[token]
        if not hasattr(command, "commands"):
            break
    assert not hasattr(command, "commands"), f"Missing subcommand in {line}"

    options = {
        name: param
        for param in command.params
        if param.param_type_name == "option"
        for name in (*param.opts, *param.secondary_opts)
    }
    arguments = [
        param for param in command.params if param.param_type_name == "argument"
    ]
    positionals = []
    for token in tokens:
        if not token.startswith("-"):
            positionals.append(token)
            continue
        name, has_value, _ = token.partition("=")
        assert name in options, f"Unregistered option {name!r} in {line}"
        option = options[name]
        if option.is_flag:
            assert not has_value, f"Unexpected value for flag {name!r} in {line}"
        else:
            for _ in range(option.nargs - bool(has_value)):
                value = next(tokens, None)
                assert value is not None and not value.startswith("--"), (
                    f"Missing value for {name!r} in {line}"
                )
    assert len(positionals) >= sum(param.nargs for param in arguments if param.required)
    if all(param.nargs >= 0 for param in arguments):
        assert len(positionals) <= sum(param.nargs for param in arguments)
