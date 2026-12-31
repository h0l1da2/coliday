"""Claude 팀장 실행에 거는 PreToolUse·PostToolUse 훅. 지시문만으로는 지켜지지 않는 규칙을 프로그램이 직접 막는다.

- Agent(Task): 리뷰 담당 호출 수를 세어 상한을 넘으면 막는다 (`review_gate`).
- SendMessage: 재작업·재리뷰를 하던 팀원에게 이어서 맡기는 길이다. 받는 팀원이 리뷰 담당이면 PreToolUse 에서 상한을
  확인하고(넘었으면 막는다), 보내는 데 성공한 뒤 PostToolUse 에서 한 번 센다.
  SendMessage 의 to 는 agentId 라 역할을 알 수 없으므로, PostToolUse(Agent) 훅이 Agent 결과의 agentId 와
  subagent_type 을 작업 폴더의 agent-roles.json 에 적어 두고 그것으로 역할을 찾는다. 역할을 모르는 대상은 세지 않는다
  (모르는 대상을 리뷰로 세면 상한 뒤 구현 담당에게 보내는 재작업까지 막힌다). 단 to 가 이름이고 "review" 가 들어 있으면 센다.
- Bash: Codex 래퍼(Codex 로 일하는 팀원을 대신 실행하는 Claude 팀원)는 정해진 명령만 실행할 수 있다.
  래퍼가 백그라운드로 넘어간 Codex 를 `pgrep -f <경로>` + sleep 반복문으로 기다리다, 그 경로가 팀장과 반복문 자신의
  명령줄에도 들어 있어 영원히 끝나지 않은 일이 있었다. 래퍼가 할 일은 정해져 있으니 허용 목록 밖은 모두 막는다.
  검증 담당이 있으면 래퍼가 아닌 리뷰 담당은 빌드·테스트 명령을 검증 담당에게 맡긴다.

훅 명령은 `python -m coliday.hooks <설정 파일>` 이다. 설정 파일(작업 폴더의 hooks.json)에는 카운터 경로, 래퍼 역할과
실행 파일, 작업 명세 폴더가 들어 있다. 훅 입력의 agent_type 은 그 Bash 를 실행한 팀원 이름이다 (팀장이면 없다).
종료 코드 2 면 Claude Code 가 그 호출을 막고 stderr 를 에이전트에게 준다. 훅 자체의 문제로는 막지 않는다 (0).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import sys
from pathlib import Path

from coliday import review_gate

_PRE_MATCHER = "Agent|Task|Bash|SendMessage"
_POST_MATCHER = "Agent|Task|SendMessage"
_AGENT_ID_RE = re.compile(r'agentId\\?"?\s*:\s*\\?"?([A-Za-z0-9_-]{6,})')
_SHELL_META = set(";&|<>`$\n\\(){}*?")  # 명령을 잇거나 바꿔 치는 글자: 허용 목록 비교를 피해 가지 못하게


def write_config(
    path: Path, *, review_counter: Path, wrappers: dict[str, str], tasks_dir: str, agent_roles: Path | None = None,
    block_review_builds: bool = False,
) -> None:
    """wrappers 는 {래퍼 역할: 그 역할의 Codex 실행 파일 경로} 다.

    agent_roles 는 {agentId: 역할} 을 적어 두는 파일 (기본: 카운터 옆 agent-roles.json). 이어서 시킨 요청에서도
    이전 실행의 팀원에게 SendMessage 를 보낼 수 있으니 실행마다 비우지 않는다.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    roles = agent_roles if agent_roles is not None else review_counter.with_name("agent-roles.json")
    data = {"review_counter": str(review_counter), "wrappers": wrappers, "tasks_dir": tasks_dir,
            "agent_roles": str(roles), "block_review_builds": block_review_builds}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def claude_hooks(config: Path) -> dict:
    """`claude --settings` 에 합칠 훅 설정."""
    command = f"{shlex.quote(sys.executable)} -m coliday.hooks {shlex.quote(str(config))}"
    hook = [{"type": "command", "command": command}]
    return {"hooks": {
        "PreToolUse": [{"matcher": _PRE_MATCHER, "hooks": hook}],
        "PostToolUse": [{"matcher": _POST_MATCHER, "hooks": list(hook)}],
    }}


def _agent_id(response: object) -> str | None:
    """Agent 결과에서 agentId 를 꺼낸다. 모양이 확실하지 않아 dict 키와 결과 글 속 `agentId: <id>` 를 모두 본다."""
    if isinstance(response, dict) and isinstance(response.get("agentId"), str) and response["agentId"]:
        return response["agentId"]
    if response is None:
        return None
    text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
    found = _AGENT_ID_RE.search(text)
    return found.group(1) if found else None


def _update_roles(path: Path, entries: dict[str, str]) -> None:
    """agent_roles 파일에 {키: 역할} 을 더한다. 팀원을 동시에 띄울 수 있어 잠그고 쓴다 (review_gate.take 와 같은 방식)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        try:
            state = json.loads(fh.read() or "{}")
        except ValueError:
            state = {}
        agents = state.get("agents") if isinstance(state, dict) and isinstance(state.get("agents"), dict) else {}
        agents.update(entries)
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"agents": agents}, ensure_ascii=False))


def remember_agent(path: Path, data: dict) -> None:
    """PostToolUse(Agent) 입력에서 agentId 와 역할(subagent_type)을 적어 둔다. 하나라도 없으면 아무것도 하지 않는다."""
    tool_input = data.get("tool_input") or {}
    role = tool_input.get("subagent_type")
    agent_id = _agent_id(data.get("tool_response"))
    if not isinstance(role, str) or not role or not agent_id:
        return
    entries = {agent_id: role}
    name = tool_input.get("name")
    if isinstance(name, str) and name:
        entries[name] = role
    _update_roles(path, entries)


def agent_role(path: Path, key: str) -> str | None:
    """agentId(또는 이름)로 적어 둔 역할. 모르면 None."""
    try:
        role = json.loads(path.read_text(encoding="utf-8")).get("agents", {}).get(key)
    except (OSError, ValueError, AttributeError):
        return None
    return role if isinstance(role, str) else None


def wrapper_reason(command: str, runner: str, tasks_dir: str) -> str | None:
    """Codex 래퍼가 이 Bash 명령을 실행해도 되면 None, 아니면 막는 이유."""
    if _allowed(command.strip(), runner, tasks_dir.rstrip("/") + "/"):
        return None
    run = shlex.quote(runner)
    return (
        "coliday: Codex 래퍼는 Bash 로 다음 명령만 실행할 수 있습니다. "
        f"`{run} <작업 명세 파일>`(실행), `{run} --wait <작업 명세 파일>`(끝날 때까지 기다리기), "
        f"`{run} --resume <직전 명세 파일> <새 명세 파일>`(이전 Codex 세션 이어서 실행), "
        "`git status --short`, `git diff --stat`, `cat <작업 명세 파일>.done <작업 명세 파일>.out`. "
        "다른 명령과 묶지 말고 하나씩 실행하세요. pgrep·ps·sleep 반복문으로 기다리지 말고 --wait 를 쓰세요."
    )


def _allowed(command: str, runner: str, tasks_prefix: str) -> bool:
    if not command or any(ch in _SHELL_META for ch in command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    # 명세 폴더 안의 경로를 한 가지 표기로만 받는다: `..`(탈출), `.`·빈 조각(같은 파일의 다른 표기)을 막는다
    in_tasks = lambda path: path.startswith(tasks_prefix) and all(
        part not in ("", ".", "..") for part in path[len(tasks_prefix):].split("/"))
    head, rest = tokens[0], tokens[1:]
    if head == runner:
        if rest[:1] == ["--resume"]:
            return len(rest) == 3 and in_tasks(rest[1]) and in_tasks(rest[2]) and os.path.normpath(rest[1]) != os.path.normpath(rest[2])
        if rest[:1] == ["--wait"]:
            rest = rest[1:]
        return len(rest) == 1 and in_tasks(rest[0])
    if head == "git":
        if rest[:1] == ["-C"] and len(rest) >= 2:
            rest = rest[2:]
        return rest in (["status", "--short"], ["diff", "--stat"])
    if head == "cat":
        return bool(rest) and all(in_tasks(p) and p.endswith((".done", ".out")) for p in rest)
    return False


_REVIEW_BUILD_RE = re.compile(
    r"(?:gradlew|mvnw|gradle|mvn|pytest|tox|nox|make"
    r"|(?:cargo|go) (?:build|test|vet)|cargo check"
    r"|(?:npm|pnpm|yarn|bun)(?: run)? (?:test|build|lint|check|verify)"
    r"|python3? -m (?:pytest|unittest|tox)"
    r"|npx (?:jest|vitest|tsc|playwright))\b"
)


def _is_build_command(words: list[str]) -> bool:
    i = 0
    while i < len(words):
        head = os.path.basename(words[i])
        if head in ("env", "time", "nohup") or re.match(r"[A-Za-z_]\w*=", words[i]):
            i += 1
        elif head in ("uv", "poetry") and words[i + 1:i + 2] == ["run"]:
            i += 2
        elif head == "timeout" and i + 1 < len(words) and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", words[i + 1]):
            i += 2
        else:
            return bool(_REVIEW_BUILD_RE.match(" ".join([head, *words[i + 1:i + 3]])))
    return False


def _command_end(lines: list[str], start: int) -> int:
    """따옴표 밖에서 끝나는 첫 줄 다음 위치. 끝까지 닫히지 않으면 기존처럼 한 줄씩 판정한다."""
    quote = None
    for i in range(start, len(lines)):
        escaped = False
        for char in lines[i]:
            if escaped:
                escaped = False
            elif char == "\\" and quote != "'":
                escaped = True
            elif char == quote:
                quote = None
            elif quote is None and char in ("'", '"'):
                quote = char
        if quote is None:
            return i + 1
    return start + 1


def reviewer_build_reason(command: str) -> str | None:
    """각 명령의 앞부분만 검사해 검색어나 파일명에 든 빌드 도구 이름은 허용한다."""
    heredoc = None
    strip_tabs = False
    lines = command.splitlines()
    start = 0
    while start < len(lines):
        if heredoc is not None:
            line = lines[start]
            start += 1
            if (line.lstrip("\t") if strip_tabs else line) == heredoc:
                heredoc = None
            continue
        end = _command_end(lines, start)
        line = "\n".join(lines[start:end])
        start = end
        # 따옴표 안의 구분자(예: grep 'gradle|make')는 인자로 유지한다.
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|<")
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            tokens = list(lexer)
        except ValueError:
            # 짝이 맞지 않는 따옴표가 있어도 명령 앞부분은 검사한다.
            tokens = re.sub(r"([;&|]+|<<)", r" \1 ", line).split()
        words = []
        for i, word in enumerate([*tokens, ";"]):
            if word == "<<" and i + 1 < len(tokens):
                delimiter = tokens[i + 1]
                strip_tabs = delimiter.startswith("-")
                if delimiter == "-" and i + 2 < len(tokens):
                    delimiter = tokens[i + 2]
                heredoc = delimiter.removeprefix("-")
            if not re.fullmatch(r"[;&|]+", word):
                words.append(word)
                continue
            if _is_build_command(words):
                return (
                    "coliday: 리뷰 담당은 빌드·테스트를 실행하지 않습니다 (검증 담당이 돌립니다). "
                    "코드를 읽어 리뷰하고, 실행해야 가릴 수 있는 의심은 질문으로 적으세요."
                )
            words.clear()
    return None


def _send_target(config: dict, tool_input: dict) -> str:
    """SendMessage 를 받는 팀원의 역할. 기록이 없으면 to 그대로 (이름에 review 가 들면 리뷰 담당으로 센다)."""
    to = str(tool_input.get("to") or tool_input.get("recipient") or "")
    role = agent_role(Path(config["agent_roles"]), to) if config.get("agent_roles") and to else None
    return role or to


def _sent(response: object) -> bool:
    """SendMessage 가 보내졌는지. Claude Code 는 도구가 오류로 끝나면 PostToolUse 를 부르지 않으므로(PostToolUseFailure)
    여기 온 것은 성공으로 본다. 다만 결과에 실패가 드러나 있으면(success: false, is_error, error) 세지 않는다.
    결과 모양을 모르면 센다: 리뷰 상한은 세지 않을 때 끝없는 재리뷰를 막지 못한다."""
    if isinstance(response, dict):
        if response.get("success") is False or response.get("is_error") is True or response.get("error"):
            return False
    return True


def decide(config: dict, data: dict) -> str | None:
    """훅 입력 하나에 대해 막을 이유를 돌려준다. 막지 않으면 None. PostToolUse 는 기록만 하고 막지 않는다."""
    event = data.get("hook_event_name") or "PreToolUse"
    tool = data.get("tool_name")
    tool_input = data.get("tool_input") or {}
    if event != "PreToolUse":
        if event == "PostToolUse" and tool in ("Agent", "Task") and config.get("agent_roles"):
            remember_agent(Path(config["agent_roles"]), data)
        elif event == "PostToolUse" and tool == "SendMessage" and _sent(data.get("tool_response")):
            review_gate.record(Path(config["review_counter"]), _send_target(config, tool_input))
        return None
    if tool in ("Agent", "Task"):
        return review_gate.take(Path(config["review_counter"]), tool_input.get("subagent_type"))
    if tool == "SendMessage":
        # 상한만 미리 확인한다. 실제로 세는 것은 보내는 데 성공한 뒤(PostToolUse): 보내지 못해 새 Agent 로
        # 다시 맡기면 그 Agent 가 센다 (여기서 세면 재리뷰 한 번이 두 번으로 세어진다).
        return review_gate.take(Path(config["review_counter"]), _send_target(config, tool_input), consume=False)
    if tool == "Bash":
        agent_type = data.get("agent_type") or ""
        command = str(tool_input.get("command") or "")
        runner = (config.get("wrappers") or {}).get(agent_type)
        if runner:
            return wrapper_reason(command, runner, str(config.get("tasks_dir") or ""))
        if config.get("block_review_builds") and review_gate.is_review_role(agent_type):
            return reviewer_build_reason(command)
    return None


def main(argv: list[str], stdin: str) -> tuple[int, str]:
    """(종료 코드, stderr). 설정이나 입력을 읽지 못하면 막지 않는다."""
    try:
        config = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
        reason = decide(config, json.loads(stdin))
    except (IndexError, ValueError, AttributeError, KeyError, TypeError, OSError):
        return 0, ""
    return (2, reason) if reason else (0, "")


if __name__ == "__main__":
    code, message = main(sys.argv[1:], sys.stdin.read())
    if message:
        sys.stderr.write(message + "\n")
    raise SystemExit(code)
