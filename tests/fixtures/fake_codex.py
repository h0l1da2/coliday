"""테스트용 가짜 codex. 호출을 기록하고 `codex exec --json` 형태의 이벤트를 출력한다.

FAKE_CODEX_DELEGATE=<역할>[,<역할>…] 이면 팀장으로 불렸을 때 지시문에 적힌 명령으로 그 팀원에게 일을 맡긴다.
항목이 `+<역할>` 이면 그 역할의 직전 보고 끝 `[팀원 세션: <이름표>]` 중 마지막 이름표(없으면 `<역할>-9`)로
`... _agent <dir> <역할> --continue <이름표>` 를 실행해 이어서 맡긴다.

`codex exec resume <id> ...` 로 불리면 이어 실행으로 본다. FAKE_CODEX_RESUME_FAIL=1 이면 thread.started 없이
`no rollout found for thread id <id>` 를 stderr 에 쓰고 1 로 끝난다. 새로 실행할 때 thread_id 는 FAKE_CODEX_THREAD (기본 t-1).
"""
import json, os, re, subprocess, sys
from pathlib import Path

if sys.argv[1:] == ["--version"]:  # 버전 확인은 기록하지 않는다
    print(os.environ.get("FAKE_CODEX_VERSION", "codex-cli 0.171.0"))
    sys.exit(0)

stdin = sys.stdin.read()
if "--ephemeral" in sys.argv:
    # 작업을 묶는 짧은 호출 (topics.py). 팀장·팀원 실행 기록(FAKE_CODEX_ARGS)에 섞이지 않게 따로 남긴다.
    if os.environ.get("FAKE_CODEX_TOPIC_ARGS"):
        with open(os.environ["FAKE_CODEX_TOPIC_ARGS"], "a") as f:
            f.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")
    from fake_topic import answer as topic_answer  # 같은 폴더 (답 고르는 규칙은 fake_topic.py)
    answer = topic_answer("FAKE_CODEX_TOPIC", stdin, os.environ.get("FAKE_CODEX_TOPIC_ARGS"))
    if answer is None:
        sys.stderr.write("codex topic boom\n")
        sys.exit(1)
    Path(sys.argv[sys.argv.index("-o") + 1]).write_text(answer)
    sys.exit(0)
record = os.environ.get("FAKE_CODEX_ARGS")
if record:
    with open(record, "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")


def emit(**event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def command(text):
    item = {"id": "c", "type": "command_execution", "command": f"/bin/zsh -lc '{text}'", "status": "in_progress"}
    emit(type="item.started", item=item)
    emit(type="item.completed", item={**item, "status": "completed", "exit_code": 0})


resume = sys.argv[1:3] == ["exec", "resume"] and len(sys.argv) > 3
if resume:
    thread = sys.argv[3]
    if os.environ.get("FAKE_CODEX_RESUME_FAIL") == "1":
        sys.stderr.write(f"no rollout found for thread id {thread}\n")
        sys.exit(1)
else:
    thread = os.environ.get("FAKE_CODEX_THREAD", "t-1")
emit(type="thread.started", thread_id=thread)
emit(type="turn.started")
is_lead = "# 사용자 요청" in stdin
roles = [r for r in os.environ.get("FAKE_CODEX_DELEGATE", "").split(",") if r]  # 쉼표로 여러 번 차례로 맡긴다
if is_lead and roles:
    delegate = re.search(r"^(\S+ -m coliday _agent \S+) <역할>", stdin, re.M).group(1)
    reports = []  # (역할, 보고) — `+역할` 이 이어 맡길 이름표를 찾는 곳
    for entry in roles:
        role = entry.lstrip("+")
        args = [role]
        if entry.startswith("+"):
            tags = [t for r, text in reports if r == role for t in re.findall(r"\[팀원 세션: (\S+)\]", text)]
            args += ["--continue", tags[-1] if tags else f"{role}-9"]
        command(" ".join([delegate, *args]))
        done = subprocess.run(delegate.split() + args, input="로그인 구현\n세부 명세", capture_output=True, text=True)
        reports.append((role, done.stdout + done.stderr))
        emit(type="item.completed", item={"type": "agent_message",
                                          "text": f"팀원 보고({done.returncode}): {(done.stdout + done.stderr).strip()}"})
command("ls -la")
emit(type="item.completed", item={"type": "file_change", "changes": [{"path": "/repo/src/a.py", "kind": "update"}]})
member_answer = "코덱스 이어서 보고" if resume else "코덱스 팀원 보고"
emit(type="item.completed", item={"type": "agent_message", "text": "코덱스 최종 보고\n둘째 줄" if is_lead else member_answer})
if "-o" in sys.argv:  # codex exec -o <파일>: 마지막 답을 파일에도 남긴다
    Path(sys.argv[sys.argv.index("-o") + 1]).write_text(member_answer + "\n")
code = int(os.environ.get("FAKE_CODEX_EXIT", "0"))
if code:
    emit(type="turn.failed", error={"message": "codex boom"})
    sys.stderr.write("codex stderr tail\n")
else:
    emit(type="turn.completed", usage={"input_tokens": 1, "output_tokens": 1})
sys.exit(code)
