import json

import pytest

from website_cli import OperationError, cli


@pytest.mark.parametrize(
    ("code", "site_exit", "expected"),
    [
        ("PROTON_LOGIN_REQUIRED", 17, 17),
        ("INVALID_INPUT", 23, 23),
        ("INVALID_INPUT", None, 2),
        ("FAILED", None, 1),
    ],
)
def test_main_preserves_site_exit_code_and_default_errors(
    monkeypatch, capsys, code, site_exit, expected
):
    def fail(**kwargs):
        raise OperationError(code, "Owned site fixture", {"fixture": True}, exit_code=site_exit)

    monkeypatch.setattr(cli, "app", fail)
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == expected
    payload = json.loads(capsys.readouterr().out)
    assert not payload["ok"] and payload["error"]["code"] == code
    assert payload["error"]["details"] == {"fixture": True}
    if site_exit is not None:
        assert payload["error"]["exit_code"] == site_exit
