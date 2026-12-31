"""리뷰 담당 호출 상한 (review_gate.py)."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from coliday import cli, config, hooks, review_gate, team
from test_cli import env, repo  # noqa: F401 (fixture)

SRC = Path(__file__).resolve().parents[1] / "src"


def test_리뷰_담당만_세고_상한을_넘는_호출부터_막는다(tmp_path):
    counter = tmp_path / "review-count.json"
    review_gate.reset(counter)
    assert review_gate.take(counter, "coder") is None and review_gate.take(counter, None) is None
    for _ in range(team.MAX_REVIEW_CALLS):
        assert review_gate.take(counter, "reviewer") is None
    reason = review_gate.take(counter, "reviewer")
    assert reason and "리뷰 반복 상한" in reason and "남은 문제" in reason and "차단 문제 남음" in reason
    assert review_gate.take(counter, "security-Reviewer") is not None      # 이름에 review 가 든 역할은 모두 센다
    assert review_gate.take(counter, "coder") is None                      # 상한 뒤에도 다른 팀원은 막지 않는다
    assert review_gate.refused(counter) == 2

    review_gate.reset(counter)                                             # 다음 실행(요청)은 새로 센다
    assert review_gate.refused(counter) == 0 and review_gate.take(counter, "reviewer") is None


def test_동시에_불러도_상한만큼만_허용한다(tmp_path):
    counter = tmp_path / "review-count.json"
    review_gate.reset(counter)
    results = []
    threads = [threading.Thread(target=lambda: results.append(review_gate.take(counter, "reviewer"))) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(None) == team.MAX_REVIEW_CALLS and review_gate.refused(counter) == 12 - team.MAX_REVIEW_CALLS


def _hook(command, stdin):
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    return subprocess.run(command, shell=True, input=stdin, capture_output=True, text=True, env=env)


def test_훅은_리뷰_상한을_넘으면_종료_코드_2와_이유를_돌려준다(tmp_path):
    counter = tmp_path / "jobs" / "1" / "review-count.json"
    review_gate.reset(counter)
    config = tmp_path / "jobs" / "1" / "hooks.json"
    hooks.write_config(config, review_counter=counter, wrappers={}, tasks_dir=str(tmp_path / "tasks"))
    entry = hooks.claude_hooks(config)["hooks"]["PreToolUse"][0]
    assert set(entry["matcher"].split("|")) == {"Agent", "Task", "Bash", "SendMessage"}
    command = entry["hooks"][0]["command"]
    payload = lambda role: json.dumps({"tool_name": "Agent", "tool_input": {"subagent_type": role}})

    codes = [_hook(command, payload("reviewer")).returncode for _ in range(team.MAX_REVIEW_CALLS)]
    assert codes == [0] * team.MAX_REVIEW_CALLS
    blocked = _hook(command, payload("reviewer"))
    assert blocked.returncode == 2 and "리뷰 반복 상한" in blocked.stderr
    assert _hook(command, payload("coder")).returncode == 0
    assert _hook(command, "이상한 입력").returncode == 0                   # 훅 자체의 문제로 작업을 막지 않는다
    assert _hook(command.replace(str(config), str(tmp_path / "없음.json")), payload("reviewer")).returncode == 0


def test_codex_래퍼는_정해진_bash_명령만_실행할_수_있다(tmp_path):
    runner, tasks = "/h/jobs/1/codex/4-verifier", "/h/jobs/1/codex-tasks"
    spec = f"{tasks}/4-verifier-123456.md"
    ok = [
        f"{runner} {spec}", f"'{runner}' '{spec}'", f"{runner} --wait {spec}",
        "git status --short", "git diff --stat", "git -C /h/worktrees/x-1 status --short",
        f"cat {spec}.done {spec}.out",
    ]
    for command in ok:
        assert hooks.wrapper_reason(command, runner, tasks) is None, command
    blocked = [
        f'until ! pgrep -f "jobs/1/codex/4-verifier" >/dev/null; do sleep 20; done; echo DONE',
        "pgrep -f 4-verifier", "sleep 30", f"{runner} {spec} && rm -rf /", f"{runner} {spec} > /tmp/x",
        f"{runner} /etc/passwd", f"{runner} {tasks}/../../secret.md", f"cat {spec}", "cat /etc/hosts",
        f"{runner} $(echo {spec})", "git log", "git status --short; ls", "",
    ]
    for command in blocked:
        reason = hooks.wrapper_reason(command, runner, tasks)
        assert reason and "--wait" in reason, command

    config = {"review_counter": str(tmp_path / "c.json"), "wrappers": {"verifier": runner}, "tasks_dir": tasks}
    bash = lambda agent, command: {"tool_name": "Bash", "agent_type": agent, "tool_input": {"command": command}}
    assert hooks.decide(config, bash("verifier", "pgrep -f x")) is not None
    assert hooks.decide(config, bash("coder", "pgrep -f x")) is None        # 래퍼가 아닌 팀원과 팀장은 막지 않는다
    assert hooks.decide(config, bash(None, "pgrep -f x")) is None


def test_worker는_검증_담당이_있을_때만_리뷰_빌드_차단을_켠다(env, repo):
    cfg = config.load()
    assert cli.main(["run", "x", "-C", str(repo)]) == 0
    assert json.loads((cfg.job_dir(1) / "hooks.json").read_text())["block_review_builds"] is True
    cfg.team_path.write_text(json.dumps({"agents": {"verifier": None}}))
    assert cli.main(["run", "y", "-C", str(repo)]) == 0
    assert json.loads((cfg.job_dir(2) / "hooks.json").read_text())["block_review_builds"] is False


def test_리뷰_빌드_차단은_기본적으로_꺼져_있다(tmp_path):
    path = tmp_path / "hooks.json"
    hooks.write_config(path, review_counter=tmp_path / "counter.json", wrappers={}, tasks_dir=str(tmp_path))
    cfg = json.loads(path.read_text())
    assert cfg["block_review_builds"] is False
    bash = {"tool_name": "Bash", "agent_type": "reviewer", "tool_input": {"command": "./gradlew test"}}
    assert hooks.decide(cfg, bash) is None
    assert hooks.decide({}, bash) is None
    assert hooks.decide({"block_review_builds": True}, bash) is not None


def test_리뷰_담당의_빌드와_테스트는_막고_코드_조회는_허용한다():
    def review(command):
        bash = {"tool_name": "Bash", "agent_type": "reviewer", "tool_input": {"command": command}}
        return hooks.decide({"block_review_builds": True}, bash)

    blocked = [
        "./gradlew test", "cd a && ./gradlew build", "JAVA_HOME=x ./gradlew test",
        "uv run pytest -q", "npm run build", "go test ./...",
        "ls || time env A=b cargo vet", "cd a; ./mvnw verify", "cat x | npx tsc",
        "git status\npython3 -m unittest", "poetry run tox", "pnpm lint", "make", "pytest -k 'a|b'",
        "uv run python -m pytest", "poetry run python3 -m unittest", "timeout 600 ./gradlew test",
        "nohup .venv/bin/pytest", "ls & cargo check", "cd a&&pytest -k 'broken",
        "cat <<EOF\nhello\nEOF\n./gradlew test", "make <<EOF\ntext\nEOF",
    ]
    for command in blocked:
        assert review(command) == (
            "coliday: 리뷰 담당은 빌드·테스트를 실행하지 않습니다 (검증 담당이 돌립니다). "
            "코드를 읽어 리뷰하고, 실행해야 가릴 수 있는 의심은 질문으로 적으세요."
        ), command
    for command in [
        "git diff --stat", "git diff -- a.py", "grep -n gradle build.gradle", "cat build.gradle",
        "sed -n 1,20p x", "cd a && ls", "grep ./gradlew README.md", "go version", "grep -E 'a|make|b' x",
        "cat <<'EOF'\npytest -q\n./gradlew test\nEOF\nls", "cat <<- END\n\tcargo check\n\tEND",
        "uv run python -m json.tool", "timeout 3 grep pytest x", "go check", "git diff 'broken",
    ]:
        assert review(command) is None, command


def test_따옴표_안의_줄바꿈은_새_명령을_시작하지_않는다():
    for command in [
        'grep -n "a\nmake b" x', 'python3 -c "import x\npytest_stuff()"',
        "grep 'a\npytest -q' x", 'grep "a\\"b\nmake c" x',
        "cat <<EOF\n'열린 따옴표\nmake b\nEOF\nls",
    ]:
        assert hooks.reviewer_build_reason(command) is None, command
    for command in [
        'echo "a\nb"\npytest', "echo 'a\nb' && make", 'grep "broken\npytest',
        'cat <<EOF\n"열린 따옴표\nEOF\npytest\necho "끝"',
    ]:
        assert hooks.reviewer_build_reason(command) is not None, command


def test_리뷰_담당이_아니면_빌드를_허용하고_래퍼는_허용_목록을_우선한다():
    bash = {"tool_name": "Bash", "tool_input": {"command": "./gradlew test"}}
    cfg = {"block_review_builds": True}
    assert hooks.decide(cfg, bash) is None  # 팀장
    for role in ("coder", "verifier"):
        assert hooks.decide(cfg, {**bash, "agent_type": role}) is None
    assert hooks.decide(cfg, {**bash, "agent_type": "security-Reviewer"}) is not None

    config = {**cfg, "wrappers": {"reviewer": "/runner"}, "tasks_dir": "/tasks"}
    reviewer = {**bash, "agent_type": "reviewer"}
    reason = hooks.decide(config, reviewer)
    assert reason and "Codex 래퍼" in reason
    assert hooks.decide(config, {**reviewer, "tool_input": {"command": "/runner /tasks/spec.md"}}) is None


def test_codex_래퍼는_이전_세션을_이어_실행하는_resume_명령만_더_쓸_수_있다():
    runner, tasks = "/h/jobs/1/codex/4-verifier", "/h/jobs/1/codex-tasks"
    a, b = f"{tasks}/4-verifier-111111.md", f"{tasks}/4-verifier-222222.md"
    assert hooks.wrapper_reason(f"{runner} --resume {a} {b}", runner, tasks) is None
    assert hooks.wrapper_reason(f"'{runner}' --resume '{a}' '{b}'", runner, tasks) is None
    blocked = [
        f"{runner} --resume /etc/x {b}", f"{runner} --resume {a} /etc/x", f"{runner} --resume {a}",
        f"{runner} --resume {a} {b} {b}", f"{runner} --resume {tasks}/../x.md {b}", f"{runner} --resume {a} {tasks}/../x.md",
        f"{runner} --resume {a} {a}", f"{runner} --resume {a} {b}; ls", f"{runner} --resume", f"{runner} --wait --resume {a} {b}",
        # 같은 파일의 다른 표기: 직전 명세의 기록을 지우게 된다
        f"{runner} --resume {a} {tasks}/./4-verifier-111111.md", f"{runner} --resume {a} {tasks}//4-verifier-111111.md",
        f"{runner} --resume {tasks}/ {b}", f"{runner} {tasks}/./x.md",
    ]
    for command in blocked:
        reason = hooks.wrapper_reason(command, runner, tasks)
        assert reason and "--resume" in reason, command


def _post_agent(role, response):
    return {"hook_event_name": "PostToolUse", "tool_name": "Agent",
            "tool_input": {"subagent_type": role, "description": "d", "prompt": "p"}, "tool_response": response}


def _send(to, key="to", event="PreToolUse", **extra):
    return {"hook_event_name": event, "tool_name": "SendMessage", "tool_input": {key: to, "summary": "s", "message": "m"}, **extra}


def _deliver(config, to, key="to", response=None):
    """Claude Code 처럼 PreToolUse 를 거쳐, 막히지 않았으면 보낸 뒤 PostToolUse 를 부른다. PreToolUse 의 결과를 돌려준다."""
    reason = hooks.decide(config, _send(to, key))
    if reason is None:
        post = _send(to, key, "PostToolUse", tool_response=response if response is not None else {"success": True})
        assert hooks.decide(config, post) is None
    return reason


def test_훅은_agent_결과의_agentId로_역할을_기억해_리뷰_담당에게_보내는_SendMessage를_센다(tmp_path):
    counter = tmp_path / "jobs" / "1" / "review-count.json"
    review_gate.reset(counter)
    path = tmp_path / "jobs" / "1" / "hooks.json"
    hooks.write_config(path, review_counter=counter, wrappers={}, tasks_dir=str(tmp_path / "tasks"))
    config = json.loads(path.read_text())
    assert config["agent_roles"] == str(counter.with_name("agent-roles.json"))   # 작업 폴더에 둔다
    post = hooks.claude_hooks(path)["hooks"]["PostToolUse"]
    assert [set(e["matcher"].split("|")) for e in post] == [{"Agent", "Task", "SendMessage"}]
    reviews = lambda: json.loads(counter.read_text())["reviews"]

    # 동기 실행: 결과는 글 속에만 agentId 가 있다
    sync = [{"type": "text", "text": "done\nagentId: ad812833c088f05d8 (use SendMessage with to: 'ad812833c088f05d8' ...)"}]
    assert hooks.decide(config, _post_agent("reviewer", sync)) is None
    # 비동기 실행: tool_response 에 agentId 키만 있다
    assert hooks.decide(config, _post_agent("reviewer", {"isAsync": True, "agentId": "a5c40c2ecb626baf2"})) is None
    assert hooks.decide(config, _post_agent("coder", {"agentId": "acoder0000000001"})) is None
    assert hooks.agent_role(counter.with_name("agent-roles.json"), "ad812833c088f05d8") == "reviewer"
    assert hooks.agent_role(counter.with_name("agent-roles.json"), "a5c40c2ecb626baf2") == "reviewer"
    assert reviews() == 0                                                     # 기록은 세지 않는다

    assert hooks.decide(config, _send("ad812833c088f05d8")) is None and reviews() == 0  # 보내기 전에는 세지 않는다
    assert _deliver(config, "ad812833c088f05d8") is None and reviews() == 1
    assert _deliver(config, "a5c40c2ecb626baf2", key="recipient") is None and reviews() == 2
    assert _deliver(config, "acoder0000000001") is None and reviews() == 2          # 구현 담당은 세지 않는다
    assert _deliver(config, "a0123456789abcdef") is None and reviews() == 2         # 모르는 대상은 통과
    assert _deliver(config, "reviewer-2", response={"weird": 1}) is None and reviews() == 3  # 이름에 review, 모르는 결과 모양도 센다
    refused = json.loads(counter.read_text())["refused"]
    reason = _deliver(config, "ad812833c088f05d8")
    assert reason and "리뷰 반복 상한" in reason and reviews() == 3
    assert json.loads(counter.read_text())["refused"] == refused + 1         # 막은 호출은 타임라인에 알린다
    assert _deliver(config, "acoder0000000001") is None          # 상한 뒤에도 구현 담당에게 보내는 재작업은 막지 않는다


def test_보내지_못한_SendMessage_뒤_새_Agent로_재리뷰를_맡겨도_한_번만_센다(tmp_path):
    counter = tmp_path / "review-count.json"
    review_gate.reset(counter)
    config = {"review_counter": str(counter), "wrappers": {}, "tasks_dir": str(tmp_path),
              "agent_roles": str(tmp_path / "agent-roles.json")}
    reviews = lambda: json.loads(counter.read_text())["reviews"]
    agent = {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_input": {"subagent_type": "reviewer"}}

    assert hooks.decide(config, agent) is None
    hooks.decide(config, _post_agent("reviewer", {"agentId": "ad812833c088f05d8"}))
    assert reviews() == 1
    # 도구가 오류로 끝나면 Claude Code 는 PostToolUse 를 부르지 않는다
    assert hooks.decide(config, _send("ad812833c088f05d8")) is None
    # 결과에 실패가 드러난 경우도 세지 않는다
    assert _deliver(config, "ad812833c088f05d8", response={"success": False, "message": "No agent found"}) is None
    assert _deliver(config, "ad812833c088f05d8", response={"is_error": True}) is None
    assert reviews() == 1
    assert hooks.decide(config, agent) is None and reviews() == 2             # 지시문대로 새 Agent 로 다시 맡긴 재리뷰
    assert _deliver(config, "ad812833c088f05d8") is None and reviews() == 3   # 다음 정상 재리뷰는 막히지 않는다
    assert _deliver(config, "ad812833c088f05d8") is not None


def test_상한을_확인만_하는_take는_횟수를_쓰지_않고_record는_상한_뒤에도_센다(tmp_path):
    counter = tmp_path / "c.json"
    review_gate.reset(counter)
    for _ in range(team.MAX_REVIEW_CALLS + 2):
        assert review_gate.take(counter, "reviewer", consume=False) is None
    review_gate.record(counter, "coder")
    assert json.loads(counter.read_text()) == {"reviews": 0, "refused": 0}
    for _ in range(team.MAX_REVIEW_CALLS + 1):
        review_gate.record(counter, "reviewer")
    assert review_gate.take(counter, "reviewer", consume=False) is not None
    assert json.loads(counter.read_text()) == {"reviews": team.MAX_REVIEW_CALLS + 1, "refused": 1}


def test_예전_hooks_설정에는_agent_roles가_없어도_SendMessage를_막지_않는다(tmp_path):
    counter = tmp_path / "c.json"
    config = {"review_counter": str(counter), "wrappers": {}, "tasks_dir": str(tmp_path)}
    assert hooks.decide(config, _post_agent("reviewer", {"agentId": "ad812833c088f05d8"})) is None
    assert hooks.decide(config, _send("ad812833c088f05d8")) is None and not counter.exists()
    assert hooks.decide(config, {"tool_name": "SendMessage", "tool_input": {}}) is None


def test_agent_결과에서_agentId를_못_꺼내면_기록하지_않는다(tmp_path):
    roles = tmp_path / "agent-roles.json"
    hooks.remember_agent(roles, _post_agent("reviewer", {"content": [{"type": "text", "text": "no id"}]}))
    hooks.remember_agent(roles, _post_agent(None, {"agentId": "ad812833c088f05d8"}))
    assert not roles.exists()
    hooks.remember_agent(roles, {"tool_input": {"subagent_type": "reviewer", "name": "rev"},
                                 "tool_response": json.dumps({"agentId": "abcdef123456"})})  # 글로 온 JSON 도
    assert hooks.agent_role(roles, "abcdef123456") == "reviewer" and hooks.agent_role(roles, "rev") == "reviewer"
    assert hooks.agent_role(roles, "없음") is None and hooks.agent_role(tmp_path / "x.json", "a") is None


def test_PostToolUse_훅은_늘_통과한다(tmp_path):
    counter = tmp_path / "jobs" / "1" / "review-count.json"
    review_gate.reset(counter)
    config = tmp_path / "jobs" / "1" / "hooks.json"
    hooks.write_config(config, review_counter=counter, wrappers={}, tasks_dir=str(tmp_path / "tasks"))
    for _ in range(team.MAX_REVIEW_CALLS + 2):
        assert hooks.main([str(config)], json.dumps(_post_agent("reviewer", {"agentId": "ad812833c088f05d8"}))) == (0, "")
    assert json.loads(counter.read_text())["reviews"] == 0
    (counter.with_name("agent-roles.json")).write_text("{깨진")                # 기록 파일이 깨져도 막지 않는다
    assert hooks.main([str(config)], json.dumps(_post_agent("reviewer", {"agentId": "ad812833c088f05d8"}))) == (0, "")
    assert hooks.main([str(config)], json.dumps(_send("ad812833c088f05d8"))) == (0, "")
