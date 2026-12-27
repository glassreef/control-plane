"""Frozen-path gate tests: `validate_frozen_paths` must compare whole path segments, dotfiles included."""

from __future__ import annotations

import pytest

from gates import evaluate_transition, validate_frozen_paths


@pytest.mark.parametrize(
    ("frozen", "touched"),
    [
        (".env", ".env"),
        (".env", "./.env"),
        ("./.env", ".env"),
        (".env", "src/../.env"),
        (".env", ".//.env"),
        (".env", "/.env"),
        (".env", " .env "),
        (".github/", ".github/workflows/ci.yml"),
        (".github/", "./.github/workflows/ci.yml"),
        (".github/", "docs/../.github/workflows/ci.yml"),
        (".github", ".github/workflows/ci.yml"),
        ("secrets", "secrets/prod.key"),
        ("deploy/helm/", "deploy//helm/values.yaml"),
        ("deploy/helm/", "deploy\\helm\\values.yaml"),
        ("...hidden", "...hidden"),
        ("./", "README.md"),
        (".", ".env"),
    ],
)
def test_frozen_path_is_protected(frozen, touched):
    assert validate_frozen_paths([frozen], [touched]), f"`{touched}` slipped past frozen `{frozen}`"


@pytest.mark.parametrize(
    ("frozen", "touched"),
    [
        (".env", "env"),
        ("env", ".env"),
        (".github/", "github/workflows/ci.yml"),
        ("github/", ".github/workflows/ci.yml"),
        (".env", ".env.example"),
        (".env", ".envrc"),
        ("src/", "src2/main.py"),
        ("src", "src2/main.py"),
        ("...hidden", "hidden"),
        ("", "README.md"),
        ("   ", "README.md"),
        (".env", ""),
    ],
)
def test_unfrozen_path_is_not_blocked(frozen, touched):
    assert validate_frozen_paths([frozen], [touched]) == []


def test_violation_message_keeps_the_real_dotfile_name():
    assert validate_frozen_paths([".env"], ["./.env"]) == ["Frozen file modified: `.env`"]
    assert validate_frozen_paths([".github/"], [".github/workflows/ci.yml"]) == [
        "Frozen subtree modified: `.github/workflows/ci.yml` matches `.github/`"
    ]


def _review_card(frozen: list[str], touched: list[str]) -> dict:
    return {
        "title": "t",
        "body": "b",
        "status": "in_progress",
        "frozen_paths": frozen,
        "evidence": {"summary": "12 passed", "touched_paths": touched},
    }


def test_review_gate_blocks_a_frozen_dotfile_reached_by_traversal():
    result = evaluate_transition(_review_card([".env"], ["src/../.env"]), "review")
    assert not result.allowed
    assert result.violations == ("Frozen file modified: `.env`",)


def test_review_gate_does_not_block_a_lookalike_of_a_frozen_dotfile():
    assert evaluate_transition(_review_card([".env"], ["env"]), "review").allowed
