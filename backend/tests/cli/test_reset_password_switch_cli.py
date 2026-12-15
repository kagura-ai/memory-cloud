"""The recovery CLIs with password sign-in switched off (#3162).

``reset_password`` still writes the password: it says first that the
password cannot sign in until ``PASSWORD_LOGIN_ENABLED=true`` and a restart
(with the break-glass order), and choices 1 and 3 ask before they remove the
passkeys and the Google / GitHub sign-ins, the account's only ways in while
the switch is off. Choice 2 asks nothing new. ``create_admin`` prints one
line and asks nothing new.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cli import reset_password
from tests.auth._mfa_policy import set_password_login
from tests.cli.test_reset_password_revocation_cli import _Run

_COUNTS = {"webauthn_credentials": 2, "user_oauth_providers": 1}


class _SwitchRun(_Run):
    """A run that answers the confirmation too, and counts the ways in."""

    def __init__(self, choice: str, confirm: str | None) -> None:
        super().__init__(choice)
        self.confirm = confirm
        self.db.scalar.side_effect = self._scalar
        self.scalars: list[str] = []

    def _scalar(self, statement: Any) -> int:
        table = statement.get_final_froms()[0].name
        self.scalars.append(table)
        return _COUNTS[table]

    def run(self) -> None:
        session = MagicMock()
        session.return_value.__enter__.return_value = self.db
        session.return_value.__exit__.return_value = False
        answers = ["admin", self.choice]
        if self.confirm is not None:
            answers.append(self.confirm)
        answers += ["n"] if self.choice in ("2", "3") else []
        with (
            patch.object(reset_password, "create_engine"),
            patch.object(reset_password, "get_sync_database_url", return_value="x"),
            patch.object(reset_password, "get_redis_url", return_value=self.redis_url),
            patch.object(reset_password, "Session", session),
            patch.object(reset_password, "SessionManager", self.manager_cls),
            patch("builtins.input", side_effect=answers),
            patch.object(reset_password.getpass, "getpass", self.getpass),
            patch.object(reset_password, "hash_password", return_value="new-hash"),
        ):
            reset_password.reset_password()


@pytest.mark.parametrize("choice", ["1", "2", "3"])
def test_the_warning_comes_before_the_choice(monkeypatch, capsys, choice):
    set_password_login(monkeypatch, False)
    run = _SwitchRun(choice, "y" if choice != "2" else None)
    run.run()
    out = capsys.readouterr().out
    warning = out.index("Password sign-in is turned off on this deployment")
    assert warning < out.index("What do you want to reset?")
    assert "PASSWORD_LOGIN_ENABLED=true" in out
    assert "Break-glass order" in out


@pytest.mark.parametrize("choice", ["1", "3"])
def test_choices_1_and_3_name_what_they_remove_and_go_on_after_yes(monkeypatch, capsys, choice):
    set_password_login(monkeypatch, False)
    run = _SwitchRun(choice, "y")
    run.run()
    out = capsys.readouterr().out
    assert "This removes 2 passkey(s) and disconnects 1 Google / GitHub sign-in(s)" in out
    assert "NO usable sign-in" in out
    assert run.user.password_hash == "new-hash"
    assert "commit" in run.events
    # Asked before the session store is probed or a password is prompted for.
    assert run.getpass.call_count == 2


@pytest.mark.parametrize("choice", ["1", "3"])
@pytest.mark.parametrize("answer", ["", "n", "no"])
def test_choices_1_and_3_change_nothing_without_yes(monkeypatch, capsys, choice, answer):
    set_password_login(monkeypatch, False)
    run = _SwitchRun(choice, answer)
    with pytest.raises(SystemExit) as caught:
        run.run()
    assert caught.value.code == 1
    assert "Nothing was changed" in capsys.readouterr().out
    assert run.user.password_hash == "old-hash"
    assert "commit" not in run.events
    run.manager_cls.assert_not_called()
    run.getpass.assert_not_called()


def test_choice_2_asks_nothing_new(monkeypatch):
    set_password_login(monkeypatch, False)
    run = _SwitchRun("2", None)
    run.run()
    assert run.scalars == []
    assert run.user.totp_enabled is False


@pytest.mark.parametrize("choice", ["1", "2", "3"])
def test_nothing_new_with_the_switch_on(monkeypatch, capsys, choice):
    set_password_login(monkeypatch, True)
    run = _SwitchRun(choice, None)
    run.run()
    out = capsys.readouterr().out
    assert "Password sign-in is turned off" not in out
    assert run.scalars == []


def test_create_admin_prints_one_line_while_the_switch_is_off(monkeypatch, capsys):
    from cli import create_admin

    set_password_login(monkeypatch, False)
    monkeypatch.setattr(create_admin, "create_engine", MagicMock(side_effect=RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        create_admin.create_admin(skip_mcp_json=True)
    out = capsys.readouterr().out
    assert out.count("PASSWORD_LOGIN_ENABLED=false") == 1

    set_password_login(monkeypatch, True)
    with pytest.raises(RuntimeError, match="stop"):
        create_admin.create_admin(skip_mcp_json=True)
    assert "PASSWORD_LOGIN_ENABLED" not in capsys.readouterr().out
