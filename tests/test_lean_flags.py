"""Claude 팀장·팀원을 MCP·스킬·안 쓰는 도구를 끈 채 띄우는지 검증한다."""

import json
from pathlib import Path

from coliday import cli, config, worker
from coliday.config import LEAN_CLAUDE_ARGS, Config
from test_cli import env, repo  # noqa: F401  (fixture)

KEPT_TOOLS = ("Task", "Agent", "SendMessage", "Bash", "Read", "Edit", "Write", "Monitor", "TaskStop", "ToolSearch")


def _cfg(tmp_path, **kwargs):
    return Config(tmp_path / "home", "claude", "auto", **kwargs)


def _disallowed(argv):
    return argv[argv.index("--disallowedTools") + 1].split(",")


def test_기본_팀장_명령에_MCP_차단과_슬래시_명령_끄기가_있다(tmp_path):
    cmd = worker.build_command(_cfg(tmp_path), "agents.json", None, 1)
    assert "--strict-mcp-config" in cmd and "--disable-slash-commands" in cmd
    assert cmd[cmd.index("--add-dir") + 1] == str(_cfg(tmp_path).artifacts_dir(1))  # 첫 --add-dir 은 결과물 폴더


def test_disallowedTools는_팀장이_쓰는_도구를_끄지_않고_뒤_인자를_삼키지_않는다(tmp_path):
    cmd = worker.build_command(
        _cfg(tmp_path), "agents.json", "opus", 1, "s-1", add_dirs=["/extra"], settings="{}", allow=["Bash(x)"],
    )
    names = _disallowed(cmd)
    assert names and not set(names) & set(KEPT_TOOLS)
    assert all(name and " " not in name for name in names)
    after = cmd[cmd.index("--disallowedTools") + 2]
    assert after.startswith("--")  # 이어 받는 옵션 뒤에는 늘 다른 옵션이 온다
    assert cmd.index("--disallowedTools") < cmd.index("--allowedTools")
    assert "--tools" not in cmd


def test_lean_claude를_끄면_옵션을_붙이지_않는다(tmp_path):
    cmd = worker.build_command(_cfg(tmp_path, lean_claude=False), "agents.json", None, 1)
    assert not set(LEAN_CLAUDE_ARGS) & set(cmd)


def test_COLIDAY_CLAUDE_EXTRAS가_1이면_끈다(monkeypatch, tmp_path):
    monkeypatch.setenv("COLIDAY_HOME", str(tmp_path))
    monkeypatch.delenv("COLIDAY_CLAUDE_EXTRAS", raising=False)
    assert config.load().lean_claude is True
    monkeypatch.setenv("COLIDAY_CLAUDE_EXTRAS", "0")
    assert config.load().lean_claude is True
    monkeypatch.setenv("COLIDAY_CLAUDE_EXTRAS", "1")
    assert config.load().lean_claude is False


def _member_argv(env, repo, monkeypatch):
    log = env / "claude.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_ARGS_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_DELEGATE", "coder")
    assert cli.main(["model", "lead", "codex"]) == 0
    assert cli.main(["model", "coder", "sonnet"]) == 0
    assert cli.main(["run", "x", "-C", str(repo)]) == 0
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    (member,) = [c for c in calls if "--append-system-prompt" in c["argv"]]  # 묶기 호출 등은 뺀다
    return member["argv"]


def test_codex_팀장_아래_claude_팀원도_같은_옵션으로_띄운다(env, repo, monkeypatch):  # noqa: F811
    monkeypatch.delenv("COLIDAY_CLAUDE_EXTRAS", raising=False)
    argv = _member_argv(env, repo, monkeypatch)
    assert "--strict-mcp-config" in argv and "--disable-slash-commands" in argv
    assert not set(_disallowed(argv)) & set(KEPT_TOOLS)
    assert argv[argv.index("--disallowedTools") + 2].startswith("--")
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob,Edit,Write,Bash"  # 역할의 도구 지정은 그대로
    assert Path(argv[argv.index("--add-dir") + 1]).name == "artifacts"


def test_COLIDAY_CLAUDE_EXTRAS면_claude_팀원도_옵션_없이_띄운다(env, repo, monkeypatch):  # noqa: F811
    monkeypatch.setenv("COLIDAY_CLAUDE_EXTRAS", "1")
    argv = _member_argv(env, repo, monkeypatch)
    assert not set(LEAN_CLAUDE_ARGS) & set(argv)
