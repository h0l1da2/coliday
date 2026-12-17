"""Codex 팀장의 팀원 세션 이어 맡기기."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from coliday import cli, config, members, team
from test_cli import _codex_calls, _store, env, repo


def test_request는_이름표를_요청에_실어_보낸다(tmp_path, monkeypatch, capsys):
    def respond(path, data):
        assert data == {"role": "coder", "task": "수정", "continue": "coder-1"}
        response = path.with_name(path.name.replace(".req.json", ".res.json"))
        response.write_text(json.dumps({"ok": True, "text": "완료"}))

    monkeypatch.setattr(members, "_write_json", respond)
    assert members.request(tmp_path, "coder", "수정", continue_tag="coder-1") == 0
    assert capsys.readouterr().out == "완료\n"


def _delegate(repo, monkeypatch, roles, model):
    assert cli.main(["model", "lead", "codex"]) == 0
    assert cli.main(["model", roles.split(",")[0].lstrip("+"), model]) == 0
    monkeypatch.setenv("FAKE_CODEX_DELEGATE", roles)
    assert cli.main(["run", "x", "-C", str(repo)]) == 0
    stream = config.load().job_dir(1) / "stream.jsonl"
    texts = [json.loads(line).get("item", {}).get("text", "") for line in stream.read_text().splitlines()]
    return [text for text in texts if text.startswith("팀원 보고(")]


def test_codex_팀원은_같은_권한으로_이번_명세만_받는다(env, repo, monkeypatch):
    reports = _delegate(repo, monkeypatch, "reviewer,+reviewer", "codex:gpt-r")
    _, fresh, resumed = _codex_calls(env)
    assert resumed["argv"] == ["exec", "resume", "t-1", *fresh["argv"][1:]]
    assert resumed["stdin"] == "로그인 구현\n세부 명세"
    assert reports == [f"팀원 보고(0): {answer}\n\n[팀원 세션: reviewer-1]"
                       for answer in ("코덱스 팀원 보고", "코덱스 이어서 보고")]
    assert "reviewer에게 이어서 분배 (reviewer-1): 로그인 구현" in [
        e.message for e in _store().events(1) if e.kind == "dispatch"
    ]


def test_claude_팀원은_역할_지침을_유지하고_이어서_실행한다(env, repo, monkeypatch):
    log = env / "claude.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_ARGS_LOG", str(log))
    reports = _delegate(repo, monkeypatch, "coder,+coder", "sonnet")
    fresh, resumed = map(json.loads, log.read_text().splitlines())
    assert resumed["argv"] == [*fresh["argv"], "--resume", "s-1"]
    assert "--append-system-prompt" in resumed["argv"]
    assert resumed["stdin"] == "로그인 구현\n세부 명세"
    assert reports[-1].endswith("[팀원 세션: coder-1]")


def test_모르는_이름표면_새로_시작한다(env, repo, monkeypatch):
    report, = _delegate(repo, monkeypatch, "+coder", "sonnet")
    assert "--resume" not in json.loads((env / "args.json").read_text())["argv"]
    assert "coder-9" in report and "새로 시작함" in report
    assert report.endswith("[팀원 세션: coder-1]")


@pytest.mark.parametrize("model", ["codex", "sonnet"])
def test_세션을_잇지_못하면_이전_명세와_보고를_붙여_한번만_재실행한다(env, repo, monkeypatch, model):
    log = env / "claude.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_ARGS_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_RESUME_FAIL", "1")
    monkeypatch.setenv("FAKE_CLAUDE_RESUME_FAIL", "1")
    first, last = _delegate(repo, monkeypatch, "coder,+coder", model)
    if model == "codex":
        _, fresh, resumed, retry = _codex_calls(env)
        assert resumed["argv"][:3] == ["exec", "resume", "t-1"]
    else:
        fresh, resumed, retry = map(json.loads, log.read_text().splitlines())
        assert resumed["argv"][-2:] == ["--resume", "s-1"]
    assert retry["argv"] == fresh["argv"]
    answer = first.splitlines()[0].removeprefix("팀원 보고(0): ")
    assert f"## 이전 작업 명세\n로그인 구현\n세부 명세\n## 이전 보고\n{answer}\n## 이번에 할 일\n로그인 구현\n세부 명세" in retry["stdin"]
    assert last.startswith("팀원 보고(0): 이름표 coder-1 의 이전 세션을 잇지 못해 새로 시작함")
    assert last.endswith("[팀원 세션: coder-1]")


def test_이어_맡긴_리뷰도_상한에_센다(env, repo, monkeypatch):
    limit = team.MAX_REVIEW_CALLS
    reports = _delegate(repo, monkeypatch, "reviewer" + ",+reviewer" * limit, "codex")
    assert [r.startswith("팀원 보고(0)") for r in reports] == [True] * limit + [False]
    assert "리뷰 반복 상한" in reports[-1]
    assert len(_codex_calls(env)) == limit + 1


def test_작업을_이어서_시키면_저장한_팀원_세션을_읽는다(env, repo, monkeypatch):
    _delegate(repo, monkeypatch, "coder", "sonnet")
    path = config.load().job_dir(1) / "member-sessions.json"
    saved = json.loads(path.read_text())
    assert saved["coder-1"]["session_id"] == "s-1"
    # 가짜 팀장은 이번 실행에서 받은 보고가 없으면 coder-9 로 요청한다.
    path.write_text(json.dumps({"coder-9": saved["coder-1"]}))
    monkeypatch.setenv("FAKE_CODEX_DELEGATE", "+coder")
    assert cli.main(["continue", "1", "더"]) == 0
    assert json.loads((env / "args.json").read_text())["argv"][-2:] == ["--resume", "s-1"]
    assert list(json.loads(path.read_text())) == ["coder-9"]


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_조작된_세션_ID는_명령에_넣지_않고_새로_시작한다(env, repo, monkeypatch, engine):
    sid = "--dangerously-skip-permissions"
    path = config.load().job_dir(1) / "member-sessions.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"coder-9": {"role": "coder", "engine": engine, "session_id": sid}}))
    log = env / "claude.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_ARGS_LOG", str(log))
    report, = _delegate(repo, monkeypatch, "+coder", "codex" if engine == "codex" else "sonnet")
    if engine == "codex":
        _, call = _codex_calls(env)
        assert "# 작업 명세" in call["stdin"]
    else:
        call, = map(json.loads, log.read_text().splitlines())
    assert not {sid, "resume", "--resume"}.intersection(call["argv"])
    assert "새로 시작함" in report
    assert json.loads(path.read_text())["coder-9"]["session_id"] is None


def test_translator가_준_잘못된_세션_ID는_저장하지_않는다(env, repo, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_THREAD", "--bad")
    _delegate(repo, monkeypatch, "coder", "codex")
    path = config.load().job_dir(1) / "member-sessions.json"
    assert json.loads(path.read_text())["coder-1"]["session_id"] is None


@pytest.mark.parametrize("sid", ["", "_id", "a b", "a\n", "가", "a" * 201, 123])
def test_형식에_맞지_않는_세션_ID는_버린다(sid):
    assert members.MemberSession("coder", "codex", sid).session_id is None
    valid = "1A_-" * 50
    assert members.MemberSession("coder", "codex", valid).session_id == valid


def test_동시에_같은_이름표로_요청하면_한번만_리뷰한다(env, repo, monkeypatch, capsys):
    monkeypatch.setattr(members, "_POLL_SEC", 0.02)
    cfg = config.load()
    job = _store().create_job(prompt="x", repo=str(repo), workdir=str(repo), model="codex")
    counter = cfg.job_dir(job.id) / "review-count.json"
    server = members.Server(cfg, job, {"reviewer": {"model": "sonnet"}}, review_counter=counter)
    server.start()
    try:
        assert members.request(server.directory, "reviewer", "처음") == 0
        monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "0.4")
        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(members.request, server.directory, "reviewer", "다시", continue_tag="reviewer-1")
                       for _ in range(2)]
            assert sorted(f.result(timeout=5) for f in results) == [0, 1]
        assert "아직 실행 중" in capsys.readouterr().out
        assert json.loads(counter.read_text()) == {"reviews": 2, "refused": 0}
    finally:
        server.stop()


def test_이어서_시작한_뒤의_실패는_재실행하지_않는다(env, repo, monkeypatch):
    _delegate(repo, monkeypatch, "coder", "codex")
    store = _store()
    server = members.Server(config.load(), store.get_job(1), {"coder": {"model": "codex"}})
    monkeypatch.setenv("FAKE_CODEX_EXIT", "3")
    server.start()
    try:
        ok, report = server._run(store, "coder", "다시", "coder-1")
        assert not ok and report.endswith("[팀원 세션: coder-1]")
        assert "새로 시작함" not in report
        _, _, resumed = _codex_calls(env)
        assert resumed["argv"][:3] == ["exec", "resume", "t-1"]
    finally:
        server.stop()
        store.close()
