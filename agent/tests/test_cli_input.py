"""Exercise terminal editing without an API key or a real console."""
import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from agent import cli


def test_multiline_paste_can_be_edited_before_submission(monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("解释这段代码\r")
        pipe.send_text("\x1b[200~def f():\r\n    return 1\r\n\r\nprint(f())x\x1b[201~")
        pipe.send_text("\x7f\x1b\r")
        assert cli._read_chat_input() == "解释这段代码\ndef f():\n    return 1\n\nprint(f())"


def test_cancel_discards_draft_and_empty_ctrl_d_exits(monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("draft\x03")
        with pytest.raises(KeyboardInterrupt):
            cli._read_chat_input()
        pipe.send_text("/goal status\x1b\r")
        assert cli._read_chat_input() == "/goal status"
        pipe.send_text("\x04")
        with pytest.raises(EOFError):
            cli._read_chat_input()
