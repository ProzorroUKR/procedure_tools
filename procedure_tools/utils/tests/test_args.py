from pathlib import Path

import pytest

from procedure_tools.main import parse_args

REQUIRED = [
    "https://api.example",
    "api-token",
    "https://ds.example",
    "ds-user",
    "ds-pass",
]


def test_parse_args_positional_cli_still_works() -> None:
    args = parse_args(REQUIRED + ["--data", "aboveThreshold"], environ={}, search_dirs=["/nonexistent"])
    assert args.host == "https://api.example"
    assert args.token == "api-token"
    assert args.ds_host == "https://ds.example"
    assert args.ds_username == "ds-user"
    assert args.ds_password == "ds-pass"
    assert args.data == ["aboveThreshold"]
    assert args.env_file is None


def test_parse_args_loads_env_file_and_cli_overrides(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.sandbox"
    env_file.write_text(
        "API_HOST=https://from-env\n"
        "API_TOKEN=env-token\n"
        "DS_HOST=https://ds-from-env\n"
        "DS_USERNAME=env-user\n"
        "DS_PASSWORD=env-pass\n"
        "API_PATH=/api/from-env/\n"
        "DATA=reporting,aboveThreshold\n"
        "ACCELERATION=123\n"
        "DEBUG=true\n",
        encoding="utf-8",
    )
    args = parse_args(
        ["--env", "sandbox", "--token", "cli-token", "--data", "belowThreshold", "--path", "/api/cli/"],
        environ={},
        search_dirs=[str(tmp_path)],
    )
    assert args.env_file == str(env_file)
    assert args.host == "https://from-env"
    assert args.token == "cli-token"
    assert args.ds_host == "https://ds-from-env"
    assert args.ds_username == "env-user"
    assert args.ds_password == "env-pass"
    assert args.path == "/api/cli/"
    assert args.data == ["belowThreshold"]
    assert args.acceleration == 123
    assert args.debug is True


def test_parse_args_disable_complaints_and_claims(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "API_HOST=https://from-env\n"
        "API_TOKEN=env-token\n"
        "DS_HOST=https://ds-from-env\n"
        "DS_USERNAME=env-user\n"
        "DS_PASSWORD=env-pass\n"
        "DISABLE_COMPLAINTS=true\n"
        "DISABLE_CLAIMS=false\n"
        "DISABLE_QUESTIONS=true\n",
        encoding="utf-8",
    )
    args = parse_args(["--env", str(env_file), "--data", "belowThreshold"], environ={}, search_dirs=[str(tmp_path)])
    assert args.disable_complaints is True
    assert args.disable_claims is False
    assert args.disable_questions is True
    args = parse_args(
        ["--env", str(env_file), "--data", "belowThreshold", "--disable-claims"],
        environ={},
        search_dirs=[str(tmp_path)],
    )
    assert args.disable_claims is True
    args = parse_args(
        ["--host", "h", "--token", "t", "--ds-host", "d", "--ds-username", "u", "--ds-password", "p"], environ={}
    )
    assert args.disable_complaints is False and args.disable_claims is False and args.disable_questions is False


def test_parse_args_named_flags_override_positionals_and_env(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "API_HOST=https://from-env\n"
        "API_TOKEN=env-token\n"
        "DS_HOST=https://ds-from-env\n"
        "DS_USERNAME=env-user\n"
        "DS_PASSWORD=env-pass\n",
        encoding="utf-8",
    )
    args = parse_args(
        ["https://from-positional", "--host", "https://from-flag"],
        environ={},
        search_dirs=[str(tmp_path)],
    )
    assert args.host == "https://from-flag"
    assert args.token == "env-token"


def test_parse_args_requires_connection_settings(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        parse_args([], environ={}, search_dirs=[str(tmp_path)])


def test_parse_args_cli_env_overrides_procedure_env(tmp_path: Path) -> None:
    for name, host in (("dev", "https://dev.example"), ("sandbox", "https://sandbox.example")):
        (tmp_path / f".env.{name}").write_text(
            "\n".join(
                [
                    f"API_HOST={host}",
                    "API_TOKEN=token",
                    "DS_HOST=https://ds.example",
                    "DS_USERNAME=user",
                    "DS_PASSWORD=pass",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
    args = parse_args(
        ["--env", "sandbox"],
        environ={"PROCEDURE_ENV": "dev"},
        search_dirs=[str(tmp_path)],
    )
    assert args.host == "https://sandbox.example"
    assert args.env_file.endswith(".env.sandbox")


def test_parse_args_missing_env_file(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        parse_args(["--env", "missing"], environ={}, search_dirs=[str(tmp_path)])


def test_parse_args_disable_data_from_cli_and_env(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "API_HOST=https://from-env\n"
        "API_TOKEN=env-token\n"
        "DS_HOST=https://ds-from-env\n"
        "DS_USERNAME=env-user\n"
        "DS_PASSWORD=env-pass\n"
        "DISABLE_DATA=esco, reporting.local\n",
        encoding="utf-8",
    )
    args = parse_args(["--env", str(env_file)], environ={}, search_dirs=[str(tmp_path)])
    assert args.disable_data == ["esco", "reporting.local"]
    args = parse_args(
        ["--env", str(env_file), "--disable-data", "negotiation", "priceQuotation"],
        environ={},
        search_dirs=[str(tmp_path)],
    )
    assert args.disable_data == ["negotiation", "priceQuotation"]
    args = parse_args(REQUIRED, environ={}, search_dirs=["/nonexistent"])
    assert args.disable_data is None


def test_parse_args_multiline_disable_data_with_comments(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "API_HOST=https://from-env\n"
        "API_TOKEN=env-token\n"
        "DS_HOST=https://ds-from-env\n"
        "DS_USERNAME=env-user\n"
        "DS_PASSWORD=env-pass\n"
        'DISABLE_DATA="\n'
        "  esco             # reason one\n"
        "  # negotiation    # commented out\n"
        "  reporting.local  # reason two\n"
        '"\n'
        "DEBUG=true\n",
        encoding="utf-8",
    )
    args = parse_args(["--env", str(env_file)], environ={}, search_dirs=[str(tmp_path)])
    assert args.disable_data == ["esco", "reporting.local"]
    assert args.debug is True
