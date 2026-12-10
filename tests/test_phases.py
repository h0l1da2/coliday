"""채팅 안의 시간순 묶음(chat_phases)의 저장 계약: 연속성 불변식·구간 편집·revision·옛 표와의 공존."""

from __future__ import annotations

import sqlite3

import pytest

from coliday.events import LEAD
from coliday.store import (
    Phase, PhaseConflict, PhaseDecision, PhaseError, Store, TurnAnswer, check_phases,
)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "jobs.db")
    yield s
    s.close()


def _chat(store: Store, *follow_ups: str, prompt: str = "1", repo: str = "/r") -> int:
    """끝난 채팅 (첫 요청 + 이어서 시킨 차례들). 작업 번호."""
    job = store.create_job(prompt=prompt, repo=repo, workdir=repo, model=None).id
    store.add_event(job, LEAD, "result", f"{prompt} 보고")
    store.finish_job(job, "succeeded")
    for text in follow_ups:
        assert store.requeue_job(job, text)
        store.add_event(job, LEAD, "result", f"{text} 보고")
        store.finish_job(job, "succeeded")
    return job


def _turn_ids(store: Store, job: int) -> list[int]:
    return [t.turn_id for t in store.phase_snapshot(job).turns]


def _decide(store: Store, job: int, action: str, name: str = "", line: str | None = None) -> int:
    snap = store.phase_snapshot(job)
    turn = snap.turns[snap.classified]
    return store.append_phase_decision(
        job, PhaseDecision(turn.turn_id, action, name, f"{name or '이어서'} 요약", line or f"{turn.index}번 한 일"),
        expected_revision=snap.revision, expected_source_token=snap.source_token,
    )


def _shape(store: Store, job: int) -> list[tuple]:
    return [(p.position, p.name, p.start_index, p.end_index) for p in store.phase_snapshot(job).phases]


def _rows(store: Store) -> tuple:
    """새 세 표의 모든 줄 (바뀌지 않았는지 비교용)."""
    return tuple(
        [tuple(r) for r in store._conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2")]
        for t in ("chat_phases", "phase_turn_notes", "chat_phase_state")
    )


def _legacy(store: Store) -> tuple:
    return tuple(
        [tuple(r) for r in store._conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
        for t in ("topics", "job_topics", "bundles", "turn_bundles")
    )


def _abc(store: Store) -> tuple[int, list[Phase]]:
    """차례 6개를 [1,2] [3,4] [5,6] 세 묶음으로 나눈 채팅."""
    job = _chat(store, "2", "3", "4", "5", "6")
    for name in ("가", "나", "다"):
        _decide(store, job, "new", name)
        _decide(store, job, "continue")
    return job, list(store.phase_snapshot(job).phases)


# ── 모델 결정 덧붙이기 ─────────────────────────────────────────────────────

def test_A_B_A는_묶음_셋이고_번호는_시간순이며_차례_한_문장은_차례마다_하나다(store):
    job = _chat(store, "2", "3", "4")
    other = _chat(store, prompt="다른 채팅")
    assert _decide(store, job, "new", "주문 취소") == 1
    assert _decide(store, job, "continue", "주문 취소·환불") == 2              # 모델이 이름을 고칠 수 있다
    assert _decide(store, job, "new", "로그인") == 3
    assert _decide(store, job, "new", "주문 취소·환불") == 4                   # 같은 이름이어도 새 묶음
    _decide(store, other, "new", "다른 일")
    snap = store.phase_snapshot(job)
    assert _shape(store, job) == [(1, "주문 취소·환불", 1, 2), (2, "로그인", 3, 3), (3, "주문 취소·환불", 4, 4)]
    assert len({p.id for p in snap.phases}) == 3 and all(p.boundary_source == "model" for p in snap.phases)
    assert {n.turn_id: (n.turn_index, n.line) for n in snap.notes.values()} == {
        t: (i, f"{i}번 한 일") for i, t in enumerate(_turn_ids(store, job), 1)
    }
    assert snap.phases[0].summary == "주문 취소·환불 요약" and snap.revision == 4
    assert _shape(store, other) == [(1, "다른 일", 1, 1)]                        # 다른 채팅과 섞이지 않는다


def test_첫_차례_continue와_첫_미분류가_아닌_차례와_실행_중인_차례는_거부하고_쓰지_않는다(store):
    job = _chat(store, "2")
    snap = store.phase_snapshot(job)
    second = snap.turns[1].turn_id
    before = _rows(store)
    cases = [
        PhaseDecision(0, "continue", "x", "s", "l"),
        PhaseDecision(second, "new", "x", "s", "l"),            # 1번째보다 먼저 2번째를 묶을 수 없다
        PhaseDecision(0, "merge", "x", "s", "l"),               # type: ignore[arg-type]
        PhaseDecision(0, "new", " ", "s", "l"),
        PhaseDecision(0, "new", "x", "", "l"),
        PhaseDecision(0, "new", "x", "s", "\n"),
    ]
    for decision in cases:
        with pytest.raises(PhaseError):
            store.append_phase_decision(job, decision, expected_revision=0, expected_source_token=snap.source_token)
    assert _rows(store) == before

    running = store.create_job(prompt="p", repo="/r", workdir="/r", model=None).id
    snap = store.phase_snapshot(running)
    with pytest.raises(PhaseError, match="실행 중"):
        store.append_phase_decision(running, PhaseDecision(0, "new", "x", "s", "l"),
                                    expected_revision=0, expected_source_token=snap.source_token)
    with pytest.raises(KeyError):
        store.append_phase_decision(999, PhaseDecision(0, "new", "x", "s", "l"), expected_revision=0,
                                    expected_source_token="")


def test_모델이_쓴_글은_한_줄로_만들고_길이를_자른다(store):
    job = _chat(store)
    snap = store.phase_snapshot(job)
    store.append_phase_decision(
        job, PhaseDecision(0, "new", "이름\n" + "가" * 30, "요약 " * 100, "한  줄\n" + "나" * 200),
        expected_revision=0, expected_source_token=snap.source_token,
    )
    snap = store.phase_snapshot(job)
    [phase] = snap.phases
    assert len(phase.name) == 20 and "\n" not in phase.name and phase.name.endswith("…")
    assert len(phase.summary) == 200 and len(snap.notes[0].line) == 120 and snap.notes[0].line.startswith("한 줄 ")


def test_오래된_revision이나_바뀐_원본이면_PhaseConflict이고_쓰지_않는다(store, tmp_path):
    job = _chat(store, "2")
    old = store.phase_snapshot(job)
    _decide(store, job, "new", "가")
    before = _rows(store)
    with pytest.raises(PhaseConflict):
        store.append_phase_decision(job, PhaseDecision(0, "new", "x", "s", "l"),
                                    expected_revision=old.revision, expected_source_token=old.source_token)
    snap = store.phase_snapshot(job)
    other = Store(tmp_path / "jobs.db")                                         # 다른 프로세스가 이어서 시켰다
    assert other.requeue_job(job, "3")
    other.finish_job(job, "succeeded")
    with pytest.raises(PhaseConflict):
        store.append_phase_decision(job, PhaseDecision(snap.turns[1].turn_id, "continue", "", "s", "l"),
                                    expected_revision=snap.revision, expected_source_token=snap.source_token)
    with pytest.raises(PhaseConflict):
        store.rename_phase(job, snap.phases[0].id, "이름", expected_revision=snap.revision - 1)
    assert _rows(store) == before
    other.close()


def test_두_연결이_같은_revision으로_고치면_하나만_성공한다(store, tmp_path):
    job, phases = _abc(store)
    rev = store.phase_snapshot(job).revision
    other = Store(tmp_path / "jobs.db")
    assert other.rename_phase(job, phases[0].id, "다른 곳", expected_revision=rev) == rev + 1
    with pytest.raises(PhaseConflict):
        store.merge_previous_phase(job, phases[1].id, expected_revision=rev)
    assert _shape(store, job)[0] == (1, "다른 곳", 1, 2)
    other.close()


# ── 사람의 편집 ─────────────────────────────────────────────────────────

def test_이름을_바꾸면_manual_name이고_이후_continue는_이름을_덮지_않고_요약만_새로_쓴다(store):
    job = _chat(store, "2")
    _decide(store, job, "new", "모델 이름")
    snap = store.phase_snapshot(job)
    phase = snap.phases[0]
    for bad in ("", "  \n ", "가" * 21):
        with pytest.raises(PhaseError):
            store.rename_phase(job, phase.id, bad, expected_revision=snap.revision)
    with pytest.raises(PhaseError):
        store.rename_phase(job, 12345, "x", expected_revision=snap.revision)
    rev = store.rename_phase(job, phase.id, "  사람  이름 ", expected_revision=snap.revision)
    assert rev == snap.revision + 1
    _decide(store, job, "continue", "모델이 바꾸려는 이름")
    [phase] = store.phase_snapshot(job).phases
    assert (phase.name, phase.manual_name, phase.summary, phase.end_index) == ("사람 이름", True, "모델이 바꾸려는 이름 요약", 2)


def test_경계_차례는_이웃_묶음으로만_옮기고_요약은_구간의_한_문장으로_바뀐다(store):
    job, (a, b, c) = _abc(store)
    t = _turn_ids(store, job)
    rev = store.phase_snapshot(job).revision
    rev = store.shift_phase_boundary(job, t[2], "previous", expected_revision=rev)     # 나의 첫 차례 → 가
    snap = store.phase_snapshot(job)
    assert _shape(store, job) == [(1, "가", 1, 3), (2, "나", 4, 4), (3, "다", 5, 6)]
    assert [p.id for p in snap.phases] == [a.id, b.id, c.id]
    assert snap.phases[0].summary == "1번 한 일 2번 한 일 3번 한 일"                    # 구간 차례 한 문장을 순서대로 이었다
    assert snap.phases[1].summary == "4번 한 일"
    assert [p.boundary_source for p in snap.phases] == ["manual", "manual", "model"]
    assert snap.notes[t[2]].line == "3번 한 일"                                         # 차례 한 문장은 그대로

    rev = store.shift_phase_boundary(job, t[3], "next", expected_revision=rev)         # 한 차례뿐인 '나' 는 없어진다
    snap = store.phase_snapshot(job)
    assert _shape(store, job) == [(1, "가", 1, 3), (2, "다", 4, 6)] and snap.phases[1].id == c.id
    assert snap.phases[1].summary == "4번 한 일 5번 한 일 6번 한 일"

    for turn_id, direction in [(t[0], "previous"), (t[5], "next"), (t[1], "previous"), (t[1], "next"), (t[4], "previous")]:
        with pytest.raises(PhaseError):                                                # 첫 묶음 앞·마지막 묶음 뒤·경계 아닌 차례
            store.shift_phase_boundary(job, turn_id, direction, expected_revision=rev)
    with pytest.raises(PhaseError):
        store.shift_phase_boundary(job, 99999, "next", expected_revision=rev)
    with pytest.raises(PhaseError):
        store.shift_phase_boundary(job, t[2], "sideways", expected_revision=rev)       # type: ignore[arg-type]
    assert store.phase_snapshot(job).revision == rev


def test_이_차례부터_나누면_뒤_묶음은_사람이_정한_이름이고_첫_차례에서는_나누지_않는다(store):
    job = _chat(store, "2", "3", "4")
    _decide(store, job, "new", "가")
    for _ in range(3):
        _decide(store, job, "continue")
    snap = store.phase_snapshot(job)
    [whole] = snap.phases
    t = _turn_ids(store, job)
    with pytest.raises(PhaseError):
        store.split_phase(job, whole.id, t[0], "새 이름", expected_revision=snap.revision)
    with pytest.raises(PhaseError):
        store.split_phase(job, whole.id, t[2], " ", expected_revision=snap.revision)
    rev = store.split_phase(job, whole.id, t[2], "테스트 단계", expected_revision=snap.revision)
    snap = store.phase_snapshot(job)
    left, right = snap.phases
    assert rev == snap.revision and left.id == whole.id and right.id > whole.id
    assert _shape(store, job) == [(1, "가", 1, 2), (2, "테스트 단계", 3, 4)]
    assert right.manual_name and not left.manual_name and left.boundary_source == right.boundary_source == "manual"
    assert (left.summary, right.summary) == ("1번 한 일 2번 한 일", "3번 한 일 4번 한 일")
    with pytest.raises(PhaseError):                                                    # 다른 묶음의 차례에서는 못 나눈다
        store.split_phase(job, left.id, t[3], "x", expected_revision=rev)


def test_앞_묶음과_합치면_앞_묶음의_id와_이름을_남기고_지운_id는_다시_쓰지_않는다(store):
    job, (a, b, c) = _abc(store)
    rev = store.phase_snapshot(job).revision
    rev = store.rename_phase(job, a.id, "사람 이름", expected_revision=rev)
    with pytest.raises(PhaseError):
        store.merge_previous_phase(job, a.id, expected_revision=rev)                  # 첫 묶음
    rev = store.merge_previous_phase(job, b.id, expected_revision=rev)
    snap = store.phase_snapshot(job)
    assert [(p.id, p.name, p.manual_name, p.start_index, p.end_index) for p in snap.phases] == [
        (a.id, "사람 이름", True, 1, 4), (c.id, "다", False, 5, 6),
    ]
    assert snap.phases[1].position == 2
    assert snap.phases[0].summary == "1번 한 일 2번 한 일 3번 한 일 4번 한 일"
    with pytest.raises(PhaseError):
        store.merge_previous_phase(job, b.id, expected_revision=rev)                  # 사라진 묶음
    store.split_phase(job, c.id, _turn_ids(store, job)[5], "새", expected_revision=rev)
    assert max(p.id for p in store.phase_snapshot(job).phases) > c.id and b.id not in {
        p.id for p in store.phase_snapshot(job).phases}


def test_편집하지_않은_묶음의_updated_at은_그대로다(store):
    job, (a, b, c) = _abc(store)
    stamps = dict(store._conn.execute("SELECT id, updated_at FROM chat_phases"))
    rev = store.phase_snapshot(job).revision
    store.rename_phase(job, b.id, "새 이름", expected_revision=rev)
    after = dict(store._conn.execute("SELECT id, updated_at FROM chat_phases"))
    assert after[a.id] == stamps[a.id] and after[c.id] == stamps[c.id] and after[b.id] >= stamps[b.id]


def test_쓰는_도중_실패하면_모두_되돌린다(store, monkeypatch):
    job, (a, b, c) = _abc(store)
    before = _rows(store)
    rev = store.phase_snapshot(job).revision

    def boom(*args):
        raise RuntimeError("디스크 오류")

    monkeypatch.setattr(store, "_save_phases", lambda *a: (store._conn.execute(
        "DELETE FROM chat_phases WHERE job_id = ?", (job,)), boom()))
    with pytest.raises(RuntimeError):
        store.merge_previous_phase(job, b.id, expected_revision=rev)
    assert _rows(store) == before and not store._conn.in_transaction


def test_check_phases는_구멍_겹침_번호_어긋남과_한_문장_누락을_잡는다(store):
    job, phases = _abc(store)
    snap = store.phase_snapshot(job)
    check_phases(snap.turns, snap.phases, snap.notes)
    a, b, c = snap.phases
    from dataclasses import replace

    broken = [
        [a, replace(b, start_index=4), c],                         # 구멍
        [a, replace(b, start_index=2), c],                         # 겹침
        [a, replace(b, position=3), replace(c, position=2)],      # 번호
        [replace(a, start_index=2), b, c],                         # 1 부터가 아니다
        [a, b, replace(c, end_index=7)],                           # 없는 차례
    ]
    for phases in broken:
        with pytest.raises(PhaseError):
            check_phases(snap.turns, phases, snap.notes)
    notes = dict(snap.notes)
    notes.pop(snap.turns[3].turn_id)
    with pytest.raises(PhaseError):
        check_phases(snap.turns, snap.phases, notes)


def test_원본_차례가_밖에서_지워져_구간과_맞지_않으면_PhaseError로_알린다(store):
    job, _ = _abc(store)
    store._conn.execute("DELETE FROM events WHERE id = ?", (_turn_ids(store, job)[3],))
    with pytest.raises(PhaseError):
        store.phase_snapshot(job)


# ── 옛 표와의 공존 ───────────────────────────────────────────────────────

def test_옛_묶음_표의_쓰기와_새_묶음_표의_쓰기는_서로_건드리지_않는다(store):
    job = _chat(store, "2")
    other = _chat(store, prompt="옛 채팅")
    _decide(store, job, "new", "새 묶음")
    new_rows = _rows(store)
    # 옛 버전이 하던 쓰기: 채팅 단위 표, 레포 단위 배정·이동·빈 묶음 정리
    topic = store._conn.execute("INSERT INTO topics(repo, name) VALUES ('/r', '옛 이름')").lastrowid
    store._conn.execute("INSERT INTO job_topics(job_id, topic_id) VALUES (?, ?)", (job, topic))
    bundle = store.assign_turns(job, [TurnAnswer(0, None, "레포 묶음")], expect={})[0]
    store.move_turns(other, [0], bundle)
    store._drop_empty_bundles()
    assert _rows(store) == new_rows

    old_rows = _legacy(store)
    snap = store.phase_snapshot(job)
    rev = store.rename_phase(job, snap.phases[0].id, "사람 이름", expected_revision=snap.revision)
    _decide(store, job, "continue")
    store.split_phase(job, snap.phases[0].id, _turn_ids(store, job)[1], "둘", expected_revision=rev + 1)
    assert _legacy(store) == old_rows


def test_옛_버전이_작업을_지워도_트리거가_새_표를_치우고_다른_채팅은_남는다(store, tmp_path):
    job, kept = _chat(store, "2"), _chat(store)
    _decide(store, job, "new", "가")
    _decide(store, kept, "new", "나")
    old = sqlite3.connect(tmp_path / "jobs.db")                                 # 새 표를 모르는 옛 버전의 삭제
    old.execute("DELETE FROM jobs WHERE id = ?", (job,))
    old.commit()
    old.close()
    assert {r[0] for r in store._conn.execute("SELECT DISTINCT job_id FROM chat_phases")} == {kept}
    assert {r[0] for r in store._conn.execute("SELECT DISTINCT job_id FROM phase_turn_notes")} == {kept}
    assert {r[0] for r in store._conn.execute("SELECT job_id FROM chat_phase_state")} == {kept}
    assert store.delete_job(kept) and _rows(store) == ([], [], [])


def test_다시_열면_작업이_없는_묶음_줄만_치우고_표는_한_번만_만든다(tmp_path):
    path = tmp_path / "jobs.db"
    s = Store(path)
    job = _chat(s)
    _decide(s, job, "new", "가")
    s._conn.execute("DROP TRIGGER trg_jobs_delete_phases")                     # 트리거가 없던 때 지워진 것처럼
    gone = _chat(s, prompt="지울 채팅")
    _decide(s, gone, "new", "나")
    s._conn.execute("DELETE FROM jobs WHERE id = ?", (gone,))
    s.close()

    s = Store(path)
    assert {r[0] for r in s._conn.execute("SELECT job_id FROM chat_phases")} == {job}
    assert {r[0] for r in s._conn.execute("SELECT job_id FROM chat_phase_state")} == {job}
    assert _shape(s, job) == [(1, "가", 1, 1)]
    s.close()
    Store(path).close()


def test_옛_버전이_묶어_둔_채팅은_처음에는_미분류로_보이고_조회는_아무것도_쓰지_않는다(store):
    from coliday import topics

    job = _chat(store, "2")
    topic = store._conn.execute("INSERT INTO topics(repo, name, manual_name) VALUES ('/r', '옛 사람 이름', 1)").lastrowid
    store._conn.execute("INSERT INTO job_topics(job_id, topic_id, manual) VALUES (?, ?, 1)", (job, topic))
    store.move_turns(job, [0], None, "레포 묶음")
    before = (_rows(store), _legacy(store))
    view = topics.panel_phases(store, job)
    assert view.phases == () and len(view.loose) == 2 and view.revision == 0
    assert topics.pending(store) == [topics.PendingJob(job, 2, 2)]
    assert (_rows(store), _legacy(store)) == before                             # 옮기지도 쓰지도 않는다


def test_phase_backlog는_끝난_채팅만_env_안내문만_있는_요청은_세지_않는다(store):
    from coliday.guard import ALLOWED_NOTE

    a = _chat(store, ALLOWED_NOTE, f"{ALLOWED_NOTE}\n\n사람 글")
    running = store.create_job(prompt="p", repo="/r", workdir="/r", model=None).id
    assert store.phase_backlog([a, running, 999]) == {a: 2}
    _decide(store, a, "new", "가")
    assert store.phase_backlog([a]) == {a: 1}
    _decide(store, a, "continue")
    assert store.phase_backlog([a]) == {}
