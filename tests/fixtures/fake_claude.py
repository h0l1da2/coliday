"""테스트용 가짜 claude. 인자를 기록하고 fixture 이벤트를 출력한다.

FAKE_CLAUDE_ARGS_LOG=<파일>: 호출마다 {"argv", "stdin", "cwd"} 를 jsonl 로 덧붙인다 (FAKE_CLAUDE_ARGS 는 마지막 호출만).
FAKE_CLAUDE_RESUME_FAIL=1: 팀원(--agents 없음)이 --resume <id> 로 불리면 stream 없이
  `No conversation found with session ID: <id>` 를 stderr 에 쓰고 1 로 끝난다.
FAKE_CLAUDE_DISPATCH=<항목>[,<항목>…] (+ FAKE_CLAUDE_HOOK_LOG): --settings 의 훅을 실제로 실행한다.
  `<역할>` 은 Agent 호출 (PreToolUse, 막히지 않으면 agentId 를 담은 PostToolUse),
  `send:<역할>` 은 그 역할의 마지막 agentId(없으면 모르는 id agentffffffffffff)로 보내는 SendMessage (PreToolUse,
  막히지 않으면 PostToolUse: 아는 id 면 tool_response {"success": true}, 모르는 id 면 {"success": false}),
  `sendfail:<역할>` 은 도구가 오류로 끝난 SendMessage (PreToolUse 만, PostToolUse 없음 — Claude Code 와 같다).
  HOOK_LOG 에는 PreToolUse 결과만 [{"role", "tool", "code", "stderr"}] 로 남는다.
"""
import json, os, sys, time
from pathlib import Path

if sys.argv[1:] == ["--version"]:  # 버전 확인은 기록하지 않는다
    print(os.environ.get("FAKE_CLAUDE_VERSION", "2.1.331 (Claude Code)"))
    sys.exit(0)

stdin_prompt = sys.stdin.read()
if "--tools" in sys.argv and sys.argv[sys.argv.index("--output-format") + 1] == "json":
    # 작업을 묶는 짧은 호출 (topics.py). 팀장 실행 기록(FAKE_CLAUDE_ARGS)을 덮어쓰지 않게 따로 남긴다.
    if os.environ.get("FAKE_CLAUDE_TOPIC_ARGS"):
        with open(os.environ["FAKE_CLAUDE_TOPIC_ARGS"], "a") as f:
            f.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin_prompt, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")
    time.sleep(float(os.environ.get("FAKE_CLAUDE_TOPIC_DELAY", "0")))  # 묶기가 도는 동안의 상태를 보는 테스트용
    from fake_topic import answer as topic_answer  # 같은 폴더 (답 고르는 규칙은 fake_topic.py)
    answer = topic_answer("FAKE_CLAUDE_TOPIC", stdin_prompt, os.environ.get("FAKE_CLAUDE_TOPIC_ARGS"))
    if answer is None:
        sys.stderr.write("topic boom\n")
        sys.exit(1)
    print(json.dumps({"type": "result", "is_error": False, "result": answer}, ensure_ascii=False))
    sys.exit(0)
codex_login = None
if os.environ.get("FAKE_CLAUDE_CODEX_LOGIN") is not None and os.environ.get("CODEX_HOME"):
    login_file = Path(os.environ["CODEX_HOME"]) / "auth.json"  # 넘겨받은 Codex 로그인. 값이 있으면 그걸로 갱신한 것처럼 바꾼다
    codex_login = {"text": login_file.read_text(), "mode": oct(login_file.stat().st_mode & 0o777)}
    if os.environ["FAKE_CLAUDE_CODEX_LOGIN"]:
        login_file.write_text(os.environ["FAKE_CLAUDE_CODEX_LOGIN"])
if os.environ.get("FAKE_CLAUDE_ARGS_LOG"):
    with open(os.environ["FAKE_CLAUDE_ARGS_LOG"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin_prompt, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")
if os.environ.get("FAKE_CLAUDE_RESUME_FAIL") == "1" and "--resume" in sys.argv and "--agents" not in sys.argv:
    sys.stderr.write(f"No conversation found with session ID: {sys.argv[sys.argv.index('--resume') + 1]}\n")
    sys.exit(1)
record = os.environ.get("FAKE_CLAUDE_ARGS")
if record:
    Path(record).write_text(json.dumps(
        {"argv": sys.argv[1:], "stdin": stdin_prompt, "cwd": os.getcwd(), "pid": os.getpid(),
         "env": {k: os.environ.get(k) for k in os.environ.get("FAKE_CLAUDE_ENV", "").split(",") if k},
         "codex_login": codex_login,
         "auth": {k: os.environ[k] for k in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY") if k in os.environ}},
        ensure_ascii=False,
    ))
if os.environ.get("FAKE_CLAUDE_DISPATCH") and "--settings" in sys.argv:
    # 팀장이 Agent·SendMessage 도구로 팀원을 차례로 부른 것처럼 --settings 의 훅을 실제로 실행하고 종료 코드를 남긴다
    import re, subprocess
    settings = json.loads(sys.argv[sys.argv.index("--settings") + 1]).get("hooks", {})

    def run_hooks(event, data):
        """event 훅 중 matcher 가 도구 이름에 맞는 것을 모두 실행해 (종료 코드, stderr) 목록을 돌려준다."""
        payload = json.dumps({"hook_event_name": event, **data}, ensure_ascii=False)
        done = []
        for entry in settings.get(event, []):
            if entry.get("matcher") and not re.fullmatch(entry["matcher"], data["tool_name"]):
                continue
            for hook in entry["hooks"]:
                run = subprocess.run(hook["command"], shell=True, input=payload, capture_output=True, text=True)
                done.append((run.returncode, run.stderr))
        return done

    results, agent_ids = [], {}
    for i, item in enumerate(os.environ["FAKE_CLAUDE_DISPATCH"].split(",")):
        if item.startswith(("send:", "sendfail:")):
            role = item.split(":", 1)[1]
            data = {"tool_name": "SendMessage",
                    "tool_input": {"to": agent_ids.get(role, "agentffffffffffff"), "summary": "s", "message": "m"}}
        else:
            role = item
            data = {"tool_name": "Agent", "tool_input": {"subagent_type": role, "description": "x", "prompt": "y"}}
        pre = run_hooks("PreToolUse", data)
        results += [{"role": role, "tool": data["tool_name"], "code": code, "stderr": err} for code, err in pre]
        if item.startswith("send:") and all(code == 0 for code, _ in pre):
            known = role in agent_ids
            run_hooks("PostToolUse", {**data, "tool_response": {
                "success": known, "message": "Message sent" if known else f"No agent found: {data['tool_input']['to']}"}})
        if data["tool_name"] == "Agent" and all(code == 0 for code, _ in pre):
            agent_id = f"agent{i:012x}"
            agent_ids[role] = agent_id
            run_hooks("PostToolUse", {**data, "tool_response": {
                "agentId": agent_id,
                "content": [{"type": "text", "text": f"agentId: {agent_id} (use SendMessage with to: '{agent_id}')"}]}})
    Path(os.environ["FAKE_CLAUDE_HOOK_LOG"]).write_text(json.dumps(results, ensure_ascii=False))
if os.environ.get("FAKE_CLAUDE_SLEEP"):
    time.sleep(float(os.environ["FAKE_CLAUDE_SLEEP"]))
if os.environ.get("FAKE_CLAUDE_ARTIFACT"):  # 결과물 폴더(--add-dir 로 받은 곳)에 스크린샷을 남긴 것처럼 한다
    target = Path(sys.argv[sys.argv.index("--add-dir") + 1])
    for name in os.environ["FAKE_CLAUDE_ARTIFACT"].split(","):
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        (target / name).write_bytes(b"fake")
if os.environ.get("FAKE_CLAUDE_TOUCH"):
    Path(os.environ["FAKE_CLAUDE_TOUCH"]).write_text("new file\n")
sys.stdout.write((Path(__file__).parent / "stream.jsonl").read_text())
sys.stdout.write("not json line\n")
if os.environ.get("FAKE_CLAUDE_RESULT"):  # 마지막 보고를 바꾼다 (예: .env 허용을 기다리며 멈춘 보고)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "s-1",
                      "result": os.environ["FAKE_CLAUDE_RESULT"]}, ensure_ascii=False))
code = int(os.environ.get("FAKE_CLAUDE_EXIT", "0"))
if code:
    sys.stderr.write("boom: something failed\n")
sys.exit(code)
