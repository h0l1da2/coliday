"""coliday TUI.

┌ 프로젝트 ──────────────────────────────────────┐
└────────────────────────────────────────────────┘
┌ 작업 목록 ──────────────┐┌ 묶음 (선택한 채팅의 일) ┐
├ 타임라인 ───────────────┤├ 변경 사항 (diff) ───────┤
└─────────────────────────┘└────────────────────┘

DB 는 메인 스레드에서만 읽고 쓴다. git diff 만 백그라운드 스레드에서 계산한다.

타임라인과 diff 는 마우스로 드래그해 복사할 수 있어야 한다. Textual 은 Text 를 그리는 Static 과
Markdown 위젯만 선택을 지원하므로(RichLog, rich Syntax/Markdown 은 안 됨) 그 위젯들로만 그린다.
"""

from __future__ import annotations

import dataclasses
import functools
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import (
    Button, Checkbox, DataTable, Footer, Header, Input, Label, Markdown, OptionList, Select, Static, TextArea,
)
from textual.widgets.option_list import Option

from coliday import gitops, guard, joblist, jobs, projects, remote, team, textinput, topics, turns
from coliday import scope as scopes
from coliday.layoutkeys import LayoutKeysMixin, latin_key
from coliday.safetext import printable
from coliday.textinput import ImeInput, MultiLineInput
from coliday.config import Config
from coliday.jobs import STATUS_ICON, JobError, NotARepoError, WorktreeRemoveError
from coliday.store import FOLLOW_UP, QUEUED, RESULT, EventRow, Job, Phase, PhaseError, Store
from coliday.turns import Turn

_MAIN_ACTIONS = frozenset({
    "new_job", "focus_projects", "add_project", "rename_project", "remove_project",
    "models", "prompts", "cancel_job", "remove_job", "remove_listed_job", "timeline_scroll", "open_artifacts", "env_access",
    "copy_timeline", "bundle_menu", "bundle_rename_group", "bundle_ungroup",
})
POLL_SEC = 1.0
DIFF_EVERY_TICKS = 2
TYPING_QUIET_SEC = 1.0  # 마지막 글자 입력 뒤 이만큼은 '입력 중'으로 보고 1초 갱신을 미룬다
MAX_DEFER_TICKS = 3  # 입력 중이어도 연속으로 미루는 최대 횟수 (계속 쳐도 화면 정보는 약 4초 안에 갱신된다)
FULL_REFRESH_SEC = 10.0  # DB 가 그대로여도 이 간격으로는 다 다시 읽는다 (파일로만 바뀌는 표시: 폴더 없음·묶지 못함 등)
_TIMELINE_TURNS = 8  # 타임라인에 처음 올리는 최근 차례 수. 이전 차례는 '더 보기' 로 이만큼씩 앞에 붙인다
_ENV_BLOCKED = ".env 파일을 읽으려다 막혔습니다"  # worker 가 남기는 오류 이벤트의 글 (env 바 판정)
# .env 허용을 기다리며 끝난 작업을 묻는 작은 창
ENV_PROMPT_QUIET_SEC = 3.0  # 마지막 글자 입력 뒤 이만큼은 창을 띄우지 않는다 (조합 중인 한글을 창이 가로채지 않게)
ENV_PROMPT_EXCERPT_LINES = 6  # 창에 보이는 에이전트의 이유 발췌 줄 수
ENV_PROMPT_EXCERPT_CHARS = 400  # 발췌 글자 수 상한
ENV_PROMPT_ARM_SEC = 1.0  # 창이 뜬 뒤(그리고 '정말 허용' 단계에 들어간 뒤) 이만큼은 키·클릭으로 허용되지 않는다
ENV_PROMPT_BELL = False  # 창을 띄울 때 터미널 벨을 울릴지 (결과 알림도 벨을 쓰지 않는다)
ENV_PROMPT_STARTUP_LIMIT = 20  # 시작할 때 '허용을 기다리는 작업' 을 찾아볼 최근 작업 수
MAX_DIFF_CHARS = 300_000

_FINISHED_LABEL = {"succeeded": "완료", "failed": "실패", "cancelled": "취소"}
_OTHER_NAME = "기타"
_BUNDLE_MAX_LINES = 30  # 묶음 패널의 그룹·파생 구역에 보이는 그룹 구성·자식 줄 수 (넘으면 '… 외 N개')
_GROUP_MARK_CHARS = 8  # 작업 목록 요청 칸 앞 ▣그룹 표시에서 그룹 이름을 자르는 길이
_BUNDLE_MAX = 12  # 패널에 보이는 묶음 수 (넘으면 '… 묶음 N개 더')
_BUNDLE_PAGE = 20  # 묶음 전체 보기에서 한 번에 읽는 차례 수
_ASK_STYLE, _AI_STYLE = "cyan", "magenta"  # 내 질문과 AI 행동 (색은 보조: 기호·들여쓰기로도 구분된다)
_STATE_STYLE = {
    "done": "green", "succeeded": "green", "failed": "bold red", "cancelled": "dim", "running": "bold yellow",
    "queued": "yellow", "no_report": "dim",
}
_OTHER_CACHE_SEC = 5.0  # 작업을 다 읽어야 하는 기타 줄 판정을 다시 하기까지 (그 사이 생긴 기타 작업은 늦게 보인다)


def _while_open(method: Callable[..., None]) -> Callable[..., None]:
    """앱이 닫히는 중이면 건너뛴다 (이벤트·타이머·스레드 콜백용).

    닫을 때 화면의 위젯을 먼저 지우는데, 그 사이 쌓여 있던 이벤트(커서 이동 등)가 처리되면 지운 위젯을 찾다가
    NoMatches 로 종료 자체가 오류가 된다.
    """

    @functools.wraps(method)
    def wrapper(self: App, *args: object, **kwargs: object) -> None:
        if not self.is_running:
            return None
        return method(self, *args, **kwargs)

    return wrapper

_STATUS_STYLE = {
    "queued": "dim", "running": "bold yellow", "succeeded": "green",
    "failed": "bold red", "cancelled": "dim",
}
# 작업 목록과 묶음 패널의 작업 줄에 쓰는 상태 표시. 끝난 작업도 실행 중과 같은 동그라미로, 색만 초록으로 보인다
# (실행 중은 굵은 노랑). 색이 없는 `coliday ls` 출력은 STATUS_ICON 의 ✓ 를 그대로 쓴다.
_LIST_ICON = {**STATUS_ICON, "succeeded": "●"}
_ACTOR_COLORS = ["cyan", "green", "yellow", "blue", "magenta", "bright_cyan", "bright_green"]
_KIND_STYLE = {
    "dispatch": "bold", "done": "green", "error": "bold red", "phase": "italic", "text": "dim",
    "prompt": "bold",
}


class NewJobScreen(ModalScreen[tuple[str, str, bool, bool, int | None] | None]):
    """결과는 (요청, 디렉토리, worktree 없이, .env 읽기 허용, 파생할 부모 작업 번호 또는 None)이다."""

    BINDINGS = [Binding("escape", "close", "닫기")]

    def __init__(self, default_dir: str, derive_from: int | None = None, derive: bool = False) -> None:
        super().__init__()
        self._default_dir = default_dir
        self._derive_from = derive_from  # 작업 목록에서 고른 작업. 없으면 파생 칸이 없다
        self._derive = derive and derive_from is not None

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("새 작업", id="dialog-title")
            yield MultiLineInput(placeholder="팀장에게 시킬 일 (Enter 시작 · Shift+Enter/Ctrl+J 줄바꿈)", id="prompt")
            if self._derive_from is not None:
                yield Checkbox(f"선택한 작업 #{self._derive_from} 에서 파생 (그 변경 위에서 새 worktree·새 세션)",
                               self._derive, id="derive")
            yield ImeInput(value=self._default_dir, placeholder="프로젝트 디렉토리 (서버는 user@host:/경로)", id="dir")
            yield Checkbox("worktree 없이 이 디렉토리에서 직접 작업", id="no-worktree")
            # 기본은 막는다: 에이전트는 사람이 여기서 켠 작업에서만 .env 를 읽을 수 있다.
            yield Checkbox("이 작업에서 .env 파일 읽기 허용 (기본: 에이전트가 읽지 못하게 막음)", id="allow-env")
            with Horizontal(id="dialog-buttons"):
                yield Button("시작", variant="primary", id="ok")
                yield Button("닫기", id="close")

    def on_mount(self) -> None:
        self._show_derive()
        self.query_one("#prompt", MultiLineInput).focus()

    @property
    def _deriving(self) -> bool:
        return self._derive_from is not None and self.query_one("#derive", Checkbox).value

    @on(Checkbox.Changed, "#derive")
    def _show_derive(self) -> None:
        # 파생 작업은 부모의 위치와 방식(worktree 여부)을 따른다: 고를 것을 잠근다.
        deriving = self._deriving
        self.query_one("#dir", Input).disabled = deriving
        self.query_one("#no-worktree", Checkbox).display = not deriving

    @on(Input.Submitted)
    @on(MultiLineInput.Submitted)
    @on(Button.Pressed, "#ok")
    def _submit(self) -> None:
        prompt = self.query_one("#prompt", MultiLineInput).value.strip()
        if not prompt:
            self.notify("요청 내용을 입력하세요.", severity="warning")
            return
        deriving = self._deriving
        self.dismiss((
            prompt, self.query_one("#dir", Input).value,
            self.query_one("#no-worktree", Checkbox).value and not deriving, self.query_one("#allow-env", Checkbox).value,
            self._derive_from if deriving else None,
        ))

    @on(Button.Pressed, "#close")
    def action_close(self) -> None:
        self.dismiss(None)


class ListMenuScreen(ModalScreen[str | None]):
    """묶음 메뉴 (ctrl+b): 고정·그룹·파생·묶음 정리, 또는 전체 보기의 차례 메뉴. 결과는 고른 항목의 id 다."""

    BINDINGS = [Binding("escape", "close", "닫기")]

    def __init__(self, items: list[tuple[str, str, bool]], title: str = "묶음 정리") -> None:
        super().__init__()
        self._items = items  # (id, 글, 쓸 수 있음)
        self._title = title

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self._title, id="dialog-title")
            # 그룹 이름에 든 대괄호가 markup 으로 해석되지 않게 Text 로 넘긴다.
            yield OptionList(*(Option(Text(label), id=key, disabled=not ok) for key, label, ok in self._items),
                             id="list-menu")
            yield Label("↑↓ 고르기 · Enter 실행 · Esc 닫기", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#list-menu", OptionList).focus()

    @on(OptionList.OptionSelected, "#list-menu")
    def _chosen(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_id)

    def action_close(self) -> None:
        self.dismiss(None)


class NameScreen(ModalScreen[str | None]):
    """이름 하나를 받는다 (그룹 만들기·이름 바꾸기)."""

    BINDINGS = [Binding("escape", "close", "닫기")]

    def __init__(self, title: str, value: str = "") -> None:
        super().__init__()
        self._title = title
        self._value = value

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(self._title), id="dialog-title")
            yield ImeInput(value=self._value, placeholder="그룹 이름", id="name")
            yield Label("Enter 로 저장, Esc 로 닫기", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#name", Input).focus()

    @on(Input.Submitted)
    def _submit(self) -> None:
        name = self.query_one("#name", Input).value.strip()
        if not name:
            self.notify("이름을 입력하세요.", severity="warning")
            return
        self.dismiss(name)

    def action_close(self) -> None:
        self.dismiss(None)


class TurnBlock(Vertical):
    """묶음 전체 보기의 차례 하나: 내 질문 블록(왼쪽 굵은 막대) + AI 가 한 일(들여쓰기, ◆ AI 머리)과 보고 전문."""

    can_focus = True

    def __init__(self, view: topics.TurnView, report: Widget | None) -> None:
        super().__init__(classes="turn-block")
        self.view = view
        self._report = report

    def compose(self) -> ComposeResult:
        turn = self.view.turn
        ask = _ask_head(turn, bold_chat=True)
        ask.append("\n")
        ask.append(turn.question)
        yield Static(ask, classes="ask")
        yield Static(_did_head(self.view), classes="ai-head")
        if self._report is not None:
            yield self._report
        else:
            yield Static(Text(_did_short(self.view), style="dim"), classes="ai-body")


class BundleScreen(ModalScreen[None]):
    """묶음 전체 보기. 열 때 얻은 PhaseDetail을 앞에서부터 20개씩 보여 준다.

    ↑↓ 로 고른 차례에서 Enter·Ctrl+B 를 누르면 차례 메뉴(앞 묶음으로·뒤 묶음으로·이 차례부터 나누기)가 열린다.
    메뉴 대상은 메뉴를 연 때의 묶음·차례와 이 창을 연 때의 revision 이다 (그사이 바뀌었으면 고치지 않고 알린다).
    """

    BINDINGS = [
        Binding("escape", "close", "닫기"),
        # 차례 블록은 스크롤 영역 안에 있어 영역의 ↑↓(스크롤)보다 먼저 잡아야 한다.
        Binding("up", "move(-1)", "이전 차례", priority=True),
        Binding("down", "move(1)", "다음 차례", priority=True),
        Binding("enter", "go", "차례 메뉴", priority=True),
        # 앱의 ctrl+b(묶음 메뉴)는 대화 상자가 떠 있으면 막히므로 여기서 받는다.
        Binding("ctrl+b", "turn_menu", "차례 메뉴", priority=True, key_display="B"),
        Binding("ctrl+y", "copy", "복사", priority=True),
    ]

    _HINT = "Esc 닫기 · ↑↓ 차례 고르기 · Enter/Ctrl+B 차례 메뉴(경계 옮기기·나누기) · Ctrl+Y 전체 복사 · 드래그하면 복사"

    def __init__(
        self, detail: topics.PhaseDetail, report: Callable[[topics.TurnView], Widget | None], focus: int | None = None,
        *, has_next: bool = False, on_turn_menu: Callable[[str, "_BundleTarget"], None] | None = None,
    ) -> None:
        super().__init__()
        self._detail = detail
        self._bundle = detail.phase
        self._count = len(detail.turns)
        self._make_report = report
        self._focus = focus
        self._has_next = has_next  # 연 때 이 묶음 뒤에 묶음이 있었다 ("뒤 묶음으로")
        self._on_turn_menu = on_turn_menu
        self._views: list[topics.TurnView] = []
        self._read = 0

    def compose(self) -> ComposeResult:
        with Vertical(id="bundle-view"):
            # 옛 DB 에 이미 저장된 이름·요약도 있으니 그릴 때 한 번 더 거른다
            yield Label(Text(f"{self._bundle.position}. {printable(self._bundle.name)} · 차례 {self._count}", style="bold"),
                        id="bv-title")
            yield Static(Text(f"요약: {printable(self._bundle.summary)}" if self._bundle.summary else "요약: 아직 없습니다",
                              style="dim"),
                         id="bv-summary")
            with VerticalScroll(id="bv-turns"):
                yield Button("다음 차례 더 보기", id="bv-more")
            yield Label(self._HINT, classes="hint", id="bv-hint")

    def on_mount(self) -> None:
        self._more()
        # 처음 고를 차례가 첫 쪽 밖이면 (예: 경계를 고친 뒤 25번째 차례) 그 차례가 든 쪽까지 읽는다.
        if self._focus is not None and any(v.turn.turn_id == self._focus for v in self._detail.turns):
            while self._read < self._count and all(v.turn.turn_id != self._focus for v in self._views):
                self._more()
        blocks = list(self.query(TurnBlock))
        target = next((b for b in blocks if b.view.turn.turn_id == self._focus), None)
        target = target or (blocks[0] if blocks else None)
        if target is not None:
            target.focus()
            self.call_after_refresh(target.scroll_visible, animate=False, top=True)

    def _more(self) -> None:
        """스냅샷의 다음 쪽을 아래에 붙인다. 화면은 처음부터 시간순이다."""
        views = list(self._detail.turns[self._read:self._read + _BUNDLE_PAGE])
        self._read += len(views)
        scroll = self.query_one("#bv-turns", VerticalScroll)
        button = self.query_one("#bv-more", Button)
        blocks = [TurnBlock(v, self._make_report(v)) for v in views]
        if blocks:
            scroll.mount(*blocks, before=button)
        self._views.extend(views)
        left = max(0, self._count - self._read)
        button.label = f"다음 차례 {min(left, _BUNDLE_PAGE)}개 더 보기 (남은 {left}개)"
        button.display = bool(left)
        running = any(v.turn.active for v in self._views)
        self.query_one("#bv-hint", Label).update(("실행 중인 차례가 있습니다 — 닫았다 열면 갱신 · " if running else "") + self._HINT)

    @on(Button.Pressed, "#bv-more")
    def _more_pressed(self) -> None:
        """더 보기: 다음 쪽을 붙이고 새로 읽은 첫 차례를 고른다 (버튼이 숨으면 포커스가 갈 곳을 잃지 않게)."""
        before = self._read
        self._more()
        if self._read > before:
            def focus_new() -> None:
                blocks = self._blocks()
                if before < len(blocks):
                    blocks[before].focus()
                    blocks[before].scroll_visible(animate=False, top=True)

            self.call_after_refresh(focus_new)

    def _blocks(self) -> list[TurnBlock]:
        return list(self.query(TurnBlock))

    def action_move(self, step: int) -> None:
        blocks = self._blocks()
        if not blocks:
            return
        focused = self.focused
        button = self.query_one("#bv-more", Button)
        if focused is button:
            # 더 보기 버튼은 마지막 차례 아래에 있다: ↑ 는 마지막 차례로, ↓ 는 그대로
            index = len(blocks) - 1 if step < 0 else -1
        elif focused in blocks:
            index = blocks.index(focused) + step  # type: ignore[arg-type]
        else:
            index = len(blocks) - 1 if step < 0 else 0
        if index >= len(blocks) or (focused is button and step > 0):
            if button.display:  # 읽은 마지막 차례에서 ↓: 더 보기 버튼으로 (Enter 면 다음 20개)
                button.focus()
                button.scroll_visible(animate=False)
            return
        if index < 0:
            index = 0
        block = blocks[index]
        block.focus()
        block.scroll_visible(animate=False, top=True)

    def action_go(self) -> None:
        focused = self.focused
        if isinstance(focused, Button):
            focused.press()
        elif isinstance(focused, TurnBlock):
            self.action_turn_menu()

    def turn_menu_items(self, view: topics.TurnView) -> list[tuple[str, str, bool]]:
        """고른 차례의 경계 편집 항목. 쓸 수 없는 항목은 이유와 함께 흐리게 보인다."""
        phase, index = self._bundle, view.turn.index
        first, last = index == phase.start_index, index == phase.end_index
        return [
            ("phase_previous", f"{index}번째 차례를 앞 묶음으로" + ("" if phase.position > 1 else " (첫 묶음입니다)")
             + ("" if first else " (묶음의 첫 차례만)"), first and phase.position > 1),
            ("phase_next", f"{index}번째 차례를 뒤 묶음으로" + ("" if self._has_next else " (마지막 묶음입니다)")
             + ("" if last else " (묶음의 마지막 차례만)"), last and self._has_next),
            ("phase_split", f"{index}번째 차례부터 나누기 (새 이름 입력)" + (" (첫 차례에서는 나눌 수 없습니다)" if first else ""),
             not first),
        ]

    def action_turn_menu(self) -> None:
        focused = self.focused
        if not isinstance(focused, TurnBlock):
            self.notify("↑↓ 로 차례를 고른 뒤 메뉴를 여세요.", severity="warning")
            return
        view = focused.view
        target = _BundleTarget(self._bundle.job_id, self._bundle, view, self._detail.revision)

        def chosen(choice: str | None) -> None:
            if choice and self._on_turn_menu is not None:
                self._on_turn_menu(choice, target)

        self.app.push_screen(ListMenuScreen(self.turn_menu_items(view), title="차례 정리"), chosen)

    def action_copy(self) -> None:
        ordered = self._detail.turns
        text = f"■ {self._bundle.name}\n" + (f"요약: {self._bundle.summary}\n" if self._bundle.summary else "")
        text += "\n".join(_turn_plain(view) for view in ordered)
        self.app.copy_to_clipboard(text)
        self.notify(f"묶음 '{self._bundle.name}' 의 차례 {len(ordered)}개를 복사했습니다", timeout=3, markup=False)

    def action_close(self) -> None:
        self.dismiss(None)


class JobTable(DataTable):
    """작업 목록. 평평하게 늘어놓는다 (고정한 작업이 맨 위, 나머지는 최근 요청 순). 줄 키는 작업 번호다."""


class BundlePanel(OptionList):
    """선택한 채팅의 묶음(한 채팅 안의 시간순 단계)들. 한 묶음은 제목 한 줄이고 Enter·클릭하면 전체 보기 창이 뜬다.

    줄 id: 'b:묶음'(제목), 'loose'(아직 묶지 않은 차례 한 줄), 'bundle-more'(묶음 더 보기),
    'gd'(접힌 그룹·파생 구역 머리), 'm:/p:/c:번호'(그룹 구성·부모·자식 작업). 메뉴 줄은 없다(Ctrl+B). 빈 줄·안내 줄은 고를 수 없다.
    단축키는 패널에 포커스가 있을 때만 동작한다 (프로젝트 목록의 ctrl+e·ctrl+x 와 겹치지 않는다).
    """

    BINDINGS = [
        Binding("right", "app.bundle_fold(True)", "그룹·파생 펼치기", key_display="→"),
        Binding("left", "app.bundle_fold(False)", "그룹·파생 접기", key_display="←"),
        Binding("ctrl+e", "app.bundle_rename_group", "그룹 이름", key_display="E"),
        Binding("ctrl+x", "app.bundle_ungroup", "그룹에서 빼기", key_display="X"),
    ]

    def on_resize(self) -> None:
        # 줄을 패널 너비로 자른다: 크기가 바뀌면(포커스로 3배 확대, 창 크기 변경) 바로 다시 그린다.
        # 1초 갱신은 DB 가 그대로면 패널을 건너뛴다. 내용이 같으면 refresh_bundle 이 snapshot 비교로 그리지 않는다.
        refresh = getattr(self.app, "refresh_bundle", None)
        if refresh is not None:
            refresh()


class FolderLine(Static):
    """타임라인의 '위치' 줄. 클릭하면 그 폴더를 연다."""

    def __init__(self, text: Text, path: str) -> None:
        super().__init__(text, classes="folder-line")
        self._path = path

    def on_click(self) -> None:
        if not self.screen.get_selected_text():  # 경로를 드래그해 복사하는 중이면 열지 않는다
            self.app.open_path(self._path)


class TimelineMore(Static):
    """타임라인 맨 위의 '이전 차례 더 보기' 줄. 클릭하거나 Tab 으로 와서 Enter 를 누르면 앞 차례를 더 올린다."""

    can_focus = True
    BINDINGS = [Binding("enter", "more", "이전 차례 더 보기", show=False)]

    async def on_click(self) -> None:
        if not self.screen.get_selected_text():  # 드래그해 복사하는 중이면 누른 것으로 보지 않는다
            await self.app.timeline_more()  # type: ignore[attr-defined]

    async def action_more(self) -> None:
        await self.app.timeline_more()  # type: ignore[attr-defined]


class ArtifactBar(Static):
    """선택한 작업의 결과물 폴더 한 줄. 클릭하면 폴더를 연다. 결과물이 없으면 숨긴다."""

    def on_click(self) -> None:
        self.app.action_open_artifacts()


class EnvBar(Static):
    """선택한 작업의 .env 읽기 상태 한 줄. 클릭하면 그 작업에 허용하거나 다시 막는다 (버튼)."""

    def on_click(self) -> None:
        self.app.action_env_access()


class ProjectTable(DataTable):
    """연결된 프로젝트 목록. 커서가 있는 줄의 프로젝트 작업만 작업 목록에 보이고, 새 작업도 거기서 시작한다.

    목록에 없는 위치의 작업이 있으면 맨 아래에 '기타' 줄이 생긴다 (키 scope.OTHER).
    """

    BINDINGS = [
        Binding("ctrl+e", "app.rename_project", "이름 바꾸기", key_display="E"),
        Binding("ctrl+x", "app.remove_project", "목록에서 빼기", key_display="X"),
    ]


_LOCAL, _SSH = "local", "ssh"


class AddProjectScreen(ModalScreen[tuple[str, str, str] | None]):
    """프로젝트 위치와 이름 입력. 결과는 (위치, 이름, 서버 비밀번호)다.

    추가할 때는 먼저 이 컴퓨터의 폴더인지 SSH 서버인지 고르고, SSH 일 때만 주소·포트·비밀번호 칸이 나온다.
    이름만 바꿀 때(adding=False)는 위치를 그대로 보여 주고 이름만 받는다.
    """

    BINDINGS = [Binding("escape", "close", "닫기")]

    def __init__(self, directory: str, name: str = "", title: str = "프로젝트 추가", adding: bool = True) -> None:
        super().__init__()
        self._directory = directory
        self._name = name
        self._title = title
        self._adding = adding

    def compose(self) -> ComposeResult:
        host, path = remote.split(self._directory)
        with Vertical(id="dialog"):
            yield Label(self._title, id="dialog-title")
            if not self._adding:
                yield ImeInput(value=self._directory, id="dir", disabled=True)
                yield ImeInput(value=self._name, placeholder="이름 (비우면 폴더 이름)", id="name")
                yield Label("Enter 로 저장, Esc 로 닫기", classes="hint")
                return
            yield Select(
                [("이 컴퓨터의 폴더", _LOCAL), ("SSH 로 접속하는 서버의 폴더", _SSH)],
                value=_LOCAL if host is None else _SSH, allow_blank=False, id="kind",
            )
            with Vertical(id="local-fields"):
                yield ImeInput(value=path if host is None else "", placeholder="프로젝트 디렉토리 (예: ~/work_dir/shop-be)", id="dir")
            with Vertical(id="ssh-fields"):
                bare, _, port = (host or "").partition(":")
                with Horizontal(id="ssh-address"):
                    yield ImeInput(value=bare, placeholder="서버 (예: dev@192.168.0.10, 또는 ~/.ssh/config 의 별칭)", id="host")
                    yield ImeInput(value=port, placeholder="포트 (22)", id="port", max_length=5)
                yield ImeInput(value=path if host is not None else "", placeholder="서버의 폴더 (예: /srv/shop, ~/shop)", id="remote-dir")
                yield ImeInput(password=True, placeholder="비밀번호 (키로 접속되면 비운다)", id="password")
            yield ImeInput(value=self._name, placeholder="이름 (비우면 폴더 이름)", id="name")
            yield Label("에이전트(claude, codex)는 이 컴퓨터에서 실행되고 SSH 로 서버의 파일을 읽고 고치고 명령을 실행한다: "
                        "서버에는 아무것도 설치하지 않아도 된다. 서버의 .env 는 읽지 못하게 막을 수 없다. "
                        "비밀번호는 한 번만 써서 이 컴퓨터의 SSH 키를 서버에 등록하고 저장하지 않는다 (그 뒤로는 키로 접속).",
                        classes="hint", id="ssh-hint")
            yield Label("Enter 로 저장, Tab 으로 칸 이동, Esc 로 닫기", classes="hint")

    def on_mount(self) -> None:
        if not self._adding:
            self.query_one("#name", Input).focus()
            return
        self._show_fields()
        self.query_one("#dir" if self._kind == _LOCAL else "#host", Input).focus()

    @property
    def _kind(self) -> str:
        return str(self.query_one("#kind", Select).value)

    def _show_fields(self) -> None:
        ssh = self._kind == _SSH
        self.query_one("#local-fields").display = not ssh
        self.query_one("#ssh-fields").display = ssh
        self.query_one("#ssh-hint").display = ssh

    @on(Select.Changed, "#kind")
    def _kind_changed(self) -> None:
        self._show_fields()

    def _text(self, selector: str) -> str:
        return self.query_one(selector, Input).value.strip()

    @on(Input.Submitted)
    def _submit(self) -> None:
        if not self._adding:
            self.dismiss((self._directory, self._text("#name"), ""))
            return
        if self._kind == _LOCAL:
            if not self._text("#dir"):
                self.notify("디렉토리를 입력하세요.", severity="warning")
                return
            self.dismiss((self._text("#dir"), self._text("#name"), ""))
            return
        host, path = self._text("#host"), self._text("#remote-dir")
        if not host or not path:
            self.notify("서버와 서버의 폴더를 입력하세요.", severity="warning")
            return
        try:
            location = f"{remote.with_port(host, self._text('#port'))}:{path}"
            remote.target(remote.split(location)[0] or "")  # 주소 형식이 틀리면 여기서 알린다
        except remote.RemoteError as exc:
            self.notify(str(exc), severity="warning")
            return
        self.dismiss((location, self._text("#name"), self.query_one("#password", Input).value))

    def action_close(self) -> None:
        self.dismiss(None)


_FOLLOW = "follow"  # 역할 선택 상자의 '기본 에이전트를 따름'


class ModelScreen(ModalScreen[dict[str, str] | None]):
    """맨 위에서 기본 에이전트를 고르고, 역할마다 에이전트와 모델을 따로 고를 수 있다.

    결과는 {역할: 값} 이고 값은 `claude`, `codex`, `claude:<모델>`, `codex:<모델>` 또는 ""(기본을 따름)이다.
    """

    BINDINGS = [Binding("escape", "close", "닫기")]

    def __init__(self, agents: dict[str, dict], models: team.Models) -> None:
        super().__init__()
        self._roles = [team.LEAD_ROLE, *agents]
        self._agents = agents
        self._models = models
        self._current = {team.LEAD_ROLE: models.lead or "", **{n: models.agents.get(n, "") for n in agents}}

    def compose(self) -> ComposeResult:
        engines = [("claude", team.CLAUDE), ("codex", team.CODEX)]
        default_engine, default_model = _split_spec(self._models.default)
        with Vertical(id="dialog"):
            yield Label("에이전트·모델 설정 (다음 실행부터 적용)", id="dialog-title")
            with Horizontal(classes="model-row"):
                yield Label("기본 에이전트", classes="model-role")
                yield Select(engines, value=default_engine, allow_blank=False, id="default-engine", classes="engine")
                yield ImeInput(value=default_model, placeholder="모델 (비우면 기본 모델)", id="default-model")
            yield Label("아래에서 따로 고르지 않은 역할은 기본 에이전트로 일한다. 모델 칸은 비우면 그 에이전트의 기본 모델.",
                        classes="hint")
            for i, role in enumerate(self._roles):  # 팀원 이름은 위젯 id 로 못 쓰는 문자가 있을 수 있어 순번을 쓴다
                engine, model = _split_spec(self._current[role]) if self._current[role] else (_FOLLOW, "")
                with Horizontal(classes="model-row"):
                    yield Label("팀장 (lead)" if role == team.LEAD_ROLE else role, classes="model-role")
                    yield Select([("기본을 따름", _FOLLOW), *engines], value=engine, allow_blank=False,
                                 id=f"engine-{i}", classes="engine")
                    yield ImeInput(value=model, placeholder=self._placeholder(role), id=f"model-{i}")
            yield Label("모델 이름은 모두 소문자로, 띄어쓰기 없이 하이픈으로 쓴다. 예: gpt-6.1-sol, opus (GPT-6.1 Sol ✗)",
                        classes="hint")
            yield Label("에이전트 codex + 모델 gpt-6.1-sol 은 codex:gpt-6.1-sol 로 저장된다.  모델 칸에서 Enter 또는 저장 버튼.",
                        classes="hint")
            with Horizontal(id="dialog-buttons"):
                yield Button("저장", variant="primary", id="ok")
                yield Button("닫기", id="close")

    def _placeholder(self, role: str) -> str:
        rows = {name: text for name, text, _ in team.model_rows(self._agents, team.Models(default=self._models.default))}
        return f"모델 (지금 기본: {rows[role]})"

    def on_mount(self) -> None:
        self.query_one("#default-engine", Select).focus()
        self._ready = False  # 처음 값을 채울 때 나오는 Changed 이벤트는 사용자가 바꾼 것이 아니다
        self.call_after_refresh(lambda: setattr(self, "_ready", True))

    @on(Select.Changed)
    def _engine_changed(self, event: Select.Changed) -> None:
        """에이전트를 바꾸면 그 줄의 모델 칸을 비운다. 모델 이름은 에이전트마다 달라 남겨 두면 codex:opus 같은 값이 된다."""
        if not getattr(self, "_ready", False):
            return
        model_id = "default-model" if event.select.id == "default-engine" else (event.select.id or "").replace("engine-", "model-")
        field = self.query_one(f"#{model_id}", Input)
        if field.value:
            field.value = ""
            self.notify("에이전트를 바꿔서 모델 칸을 비웠습니다 (비우면 그 에이전트의 기본 모델).", timeout=4)

    @on(Input.Submitted)
    @on(Button.Pressed, "#ok")
    def _submit(self) -> None:
        answer = {team.DEFAULT_ROLE: _join_spec(self.query_one("#default-engine", Select).value,
                                                self.query_one("#default-model", Input).value)}
        for i, role in enumerate(self._roles):
            engine = self.query_one(f"#engine-{i}", Select).value
            model = self.query_one(f"#model-{i}", Input).value
            answer[role] = "" if engine == _FOLLOW else _join_spec(engine, model)
        self.dismiss(answer)

    @on(Button.Pressed, "#close")
    def action_close(self) -> None:
        self.dismiss(None)


def _split_spec(spec: str) -> tuple[str, str]:
    """설정 값 → (에이전트, 모델). 에이전트 없이 모델만 쓴 값은 Claude 모델이다."""
    if team.is_codex(spec):
        return team.CODEX, team.codex_model(spec) or ""
    return team.CLAUDE, team.canonical(spec) or ""


def _join_spec(engine: object, model: str) -> str:
    model = model.strip()
    return f"{engine}:{model}" if model else str(engine)


class TeamScreen(ModalScreen[None]):
    """팀 구성: 역할을 고르면 실행에 쓰이는 프롬프트가 아래에 보이고, 고치기·추가·빼기·되돌리기를 한다."""

    # 한글 입력 상태에서 누른 ㅂ/ㅁ/ㅇ/ㄱ 도 q/a/d/r 로 동작한다 (layoutkeys: 앱이 한 곳에서 바꿔 찾는다).
    BINDINGS = [
        Binding("escape,q", "close", "닫기"),
        Binding("a", "add", "추가"),
        Binding("d", "remove", "빼기"),
        Binding("r", "reset", "기본값으로"),
    ]

    def __init__(self, cfg: Config) -> None:
        super().__init__()
        self.cfg = cfg
        self._roles: list[tuple[str, str, str]] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="team"):
            yield DataTable(id="team-table", cursor_type="row", zebra_stripes=True)
            with VerticalScroll(id="prompts"):
                yield Static(id="team-preview")
            yield Label("Enter 고치기 · a 새 팀원 · d 팀에서 빼기 · r 기본값으로 되돌리기 · Tab 프롬프트 스크롤 · Esc 닫기"
                        "   (다음 실행부터 적용)", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#team").border_title = "팀 구성과 역할별 프롬프트"
        self.query_one("#prompts").border_title = "실행에 쓰이는 프롬프트"
        table = self.query_one("#team-table", DataTable)
        table.add_columns("역할", "상태", "설명")
        self._reload()
        table.focus()

    def _reload(self, select: str | None = None) -> None:
        table = self.query_one("#team-table", DataTable)
        select = select or self._role()
        try:
            self._roles = jobs.team_roles(self.cfg)
        except JobError as exc:
            self._roles = []
            self.query_one("#team-preview", Static).update(Text(str(exc), style="bold red"))
        table.clear()
        for role, state, description in self._roles:
            style = {team.STATE_REMOVED: "dim strike", team.STATE_DEFAULT: ""}.get(state, "bold yellow")
            name = "lead (팀장)" if role == team.LEAD_ROLE else role
            table.add_row(Text(name, style=style), Text(state, style=style), Text(description, style="dim"), key=role)
        names = [r for r, _, _ in self._roles]
        if names:
            table.move_cursor(row=names.index(select) if select in names else 0)
            self._preview()

    def _role(self) -> str | None:
        table = self.query_one("#team-table", DataTable)
        return self._roles[table.cursor_row][0] if self._roles and 0 <= table.cursor_row < len(self._roles) else None

    def _state(self, role: str) -> str:
        return next(state for r, state, _ in self._roles if r == role)

    @on(DataTable.RowHighlighted, "#team-table")
    def _preview(self) -> None:
        role = self._role()
        if role is None:
            return
        try:
            if self._state(role) == team.STATE_REMOVED:
                text = Text("팀에서 뺀 역할입니다. r 을 누르면 되돌립니다.\n\n", style="bold yellow")
                text.append(jobs.role_definition(self.cfg, role)["prompt"], style="dim")
            else:
                text = Text()
                for title, body in jobs.role_prompts(self.cfg, role):
                    text.append(f"── {title} ──\n", style="bold")
                    text.append(f"{body}\n")
        except JobError as exc:
            text = Text(str(exc), style="bold red")
        self.query_one("#team-preview", Static).update(text)
        self.query_one("#prompts", VerticalScroll).scroll_home(animate=False)

    @on(DataTable.RowSelected, "#team-table")
    def action_edit(self) -> None:
        role = self._role()
        if role is None:
            return
        if self._state(role) == team.STATE_REMOVED:
            self.notify("팀에서 뺀 역할입니다. r 로 되돌린 뒤 고치세요.", severity="warning")
            return
        try:
            definition = jobs.role_definition(self.cfg, role)
        except JobError as exc:
            self.notify(str(exc), severity="error", timeout=8)
            return
        self.app.push_screen(RoleEditScreen(self.cfg, role, definition), self._edited)

    def action_add(self) -> None:
        self.app.push_screen(RoleEditScreen(self.cfg, None, {"description": "", "prompt": "", "tools": None}), self._edited)

    def _edited(self, role: str | None) -> None:
        if role:
            self._reload(role)
            self.notify(f"{role} 을(를) 저장했습니다. 다음 실행부터 적용됩니다.")

    def action_remove(self) -> None:
        role = self._role()
        if role is None or role == team.LEAD_ROLE:
            self.notify("팀장은 뺄 수 없습니다.", severity="warning")
            return
        state = self._state(role)
        if state == team.STATE_REMOVED:
            return
        if state == team.STATE_ADDED:  # 새로 넣은 역할은 빼면 정의가 사라진다
            self.app.push_screen(
                ConfirmScreen(f"{role} 을(를) 지울까요? 직접 쓴 프롬프트가 사라집니다."),
                lambda yes: self._apply(lambda: jobs.remove_role(self.cfg, role), f"{role} 을(를) 지웠습니다.") if yes else None,
            )
            return
        self._apply(lambda: jobs.remove_role(self.cfg, role), f"{role} 을(를) 팀에서 뺐습니다. r 로 되돌릴 수 있습니다.", role)

    def action_reset(self) -> None:
        role = self._role()
        if role is None:
            return
        state = self._state(role)
        if state == team.STATE_DEFAULT:
            self.notify("이미 기본값입니다.")
        elif state == team.STATE_ADDED:
            self.notify("새로 넣은 역할은 기본값이 없습니다. 지우려면 d 를 누르세요.", severity="warning")
        else:
            self._apply(lambda: jobs.reset_role(self.cfg, role), f"{role} 을(를) 기본값으로 되돌렸습니다.", role)

    def _apply(self, change, message: str, select: str | None = None) -> None:
        try:
            change()
        except JobError as exc:
            self.notify(str(exc), severity="error", timeout=8)
            return
        self._reload(select)
        self.notify(message)

    def action_close(self) -> None:
        self.dismiss(None)


class RoleEditScreen(ModalScreen[str | None]):
    """역할 하나를 고치거나(role) 새 팀원을 만든다(role=None). 저장에 성공하면 역할 이름으로 닫힌다.

    저장이 실패하면 닫지 않는다 (길게 쓴 프롬프트가 사라지지 않게).
    """

    BINDINGS = [Binding("escape", "close", "닫기"), Binding("ctrl+s", "save", "저장", priority=True)]

    def __init__(self, cfg: Config, role: str | None, definition: dict) -> None:
        super().__init__()
        self.cfg = cfg
        self._role = role
        self._definition = definition
        self._warned = False

    @property
    def _is_lead(self) -> bool:
        return self._role == team.LEAD_ROLE

    def compose(self) -> ComposeResult:
        tools = self._definition.get("tools")
        with Vertical(id="dialog"):
            title = "새 팀원" if self._role is None else ("팀장 지시문" if self._is_lead else f"{self._role} 고치기")
            yield Label(f"{title} (다음 실행부터 적용)", id="dialog-title")
            if self._role is None:
                yield ImeInput(placeholder="역할 이름 (영문·숫자·-, 예: qa)", id="role-name")
            if not self._is_lead:
                yield ImeInput(value=self._definition.get("description") or "", id="role-description",
                            placeholder="설명: 팀장이 이걸 보고 언제 맡길지 정한다 (예: 구현이 끝난 뒤 사용자 시나리오를 검수한다)")
                yield ImeInput(value=", ".join(tools) if tools else "", id="role-tools",
                            placeholder="도구를 쉼표로 (예: Read, Grep, Glob, Bash). 비우면 모든 도구. Edit·Write 가 없으면 코드를 못 고친다")
            prompt = TextArea(self._definition.get("prompt") or "", id="role-prompt", soft_wrap=True)
            prompt.cursor_blink = False  # 입력칸과 같다: 깜빡일 때마다 다시 그려 조합 중인 한글 위로 화면을 쓴다
            yield prompt
            if self._is_lead:
                yield Label("{team} 자리에 팀원 목록(이름과 설명)이, {max_attempts} 자리에 최대 시도 횟수가 들어간다. "
                            "결과물 폴더 규칙은 자동으로 뒤에 붙는다.", classes="hint")
            else:
                yield Label("재시도 규칙과 결과물 폴더 규칙은 자동으로 뒤에 붙는다. 모델은 모델 설정(Ctrl+T)에서 고른다.",
                            classes="hint")
            with Horizontal(id="dialog-buttons"):
                yield Button("저장 (Ctrl+S)", variant="primary", id="ok")
                yield Button("취소", id="close")

    def on_mount(self) -> None:
        self.query_one("#role-name" if self._role is None else "#role-prompt").focus()

    def _values(self) -> tuple[str, dict]:
        name = self._role or self.query_one("#role-name", Input).value.strip()
        values: dict = {"prompt": self.query_one("#role-prompt", TextArea).text}
        if not self._is_lead:
            values["description"] = self.query_one("#role-description", Input).value
            tools = [t.strip() for t in self.query_one("#role-tools", Input).value.split(",") if t.strip()]
            values["tools"] = tools or None
        return name, values

    def _dirty(self) -> bool:
        name, values = self._values()
        if self._role is None and name:
            return True
        return any(
            (v.strip() if isinstance(v, str) else v) != (self._definition.get(k) or (None if k == "tools" else ""))
            for k, v in values.items()
        )

    @on(Button.Pressed, "#ok")
    def action_save(self) -> None:
        name, values = self._values()
        try:
            if not name:
                raise JobError("역할 이름을 주세요.")
            if self._role is None and any(name == role for role, _, _ in jobs.team_roles(self.cfg)):
                raise JobError(f"이미 있는 역할입니다: {name}. 목록에서 골라 고치세요.")
            jobs.set_role(self.cfg, name, **values)
        except JobError as exc:
            self.notify(str(exc), severity="error", timeout=8)
            return
        self.dismiss(name)

    @on(Button.Pressed, "#close")
    def action_close(self) -> None:
        if self._dirty() and not self._warned:
            self._warned = True
            self.notify("저장하지 않은 변경이 있습니다. 버리려면 한 번 더 누르세요.", severity="warning", timeout=6)
            return
        self.dismiss(None)


class ConfirmScreen(ModalScreen[bool]):
    # 한글 입력 상태에서 누른 ㅛ/ㅜ 도 y/n 으로 동작한다 (layoutkeys).
    BINDINGS = [
        Binding("y", "answer(True)", "예"),
        Binding("n,escape", "answer(False)", "아니오"),
        Binding("left,up", "app.focus_previous", "이전", show=False),
        Binding("right,down", "app.focus_next", "다음", show=False),
    ]

    def __init__(self, question: str) -> None:
        super().__init__()
        self._question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(self._question))  # 질문에 든 대괄호가 markup 으로 해석되지 않게 한다
            with Horizontal(id="dialog-buttons"):
                yield Button("예 (y)", variant="primary", id="yes")
                yield Button("아니오 (n)", id="no")
            yield Label("←/→ 또는 Tab 으로 고르고 Enter, 마우스 클릭도 됩니다.", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#yes", Button).focus()

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)


def _env_need_excerpt(result: str | None) -> str:
    """에이전트가 .env 가 필요하다며 적은 이유. NEED_MARKER 가 든 줄 뒤(같은 줄의 뒷부분 포함)의 빈 줄이 아닌 줄들.

    최대 ENV_PROMPT_EXCERPT_LINES 줄, 합쳐 ENV_PROMPT_EXCERPT_CHARS 자까지이고 넘치면 끝에 '…' 를 붙인다. 마커가 없으면 ''.
    """
    lines = printable(result).splitlines()  # 터미널 제어 문자는 먼저 거른다
    for index, line in enumerate(lines):
        if guard.NEED_MARKER in line:
            break
    else:
        return ""
    tail = line.split(guard.NEED_MARKER, 1)[1].strip().lstrip("*_:：.-—· ").strip()  # 마크다운 꾸밈·구분 기호만 남으면 버린다
    found = [tail] if tail else []
    found += [text.strip() for text in lines[index + 1:] if text.strip()]
    picked = found[:ENV_PROMPT_EXCERPT_LINES]
    text = "\n".join(picked)
    cut = len(found) > len(picked)
    if len(text) > ENV_PROMPT_EXCERPT_CHARS:
        text, cut = text[:ENV_PROMPT_EXCERPT_CHARS].rstrip(), True
    return text + "…" if cut else text


class _UnfocusableButton(Button):
    """키보드 포커스를 받지 않는 버튼 (마우스로만 누른다). 방향키·Tab·Enter 가 버튼에 닿지 않게 한다.

    clicked_at: 마지막 클릭 이벤트가 만들어진 시각 (Pressed 메시지는 처리할 때 만들어져 실제 클릭 시각이 아니다).
    """

    can_focus = False
    clicked_at: float | None = None

    async def _on_click(self, event: events.Click) -> None:
        self.clicked_at = event.time
        await super()._on_click(event)


# 입력 이벤트(events.Key·Click 의 .time)와 같은 시계. Textual 이 메시지를 만들 때 쓰는 것으로 macOS·리눅스에서는
# time.monotonic, 윈도에서는 perf_counter 다. 처리 시각이 아니라 이벤트가 생긴 시각으로 판단해야, 화면이 잠깐 멈췄다
# 풀릴 때 쌓여 있던 키가 준비 시간을 지난 것처럼 들어오지 않는다.
from textual._time import get_time as _event_clock  # noqa: E402

_ENV_ALLOW_LABEL = "허용하고 이어서 진행 (a)"
_ENV_KEYS_HINT = "a 허용 · v 작업 보기 · Esc·Enter 나중에. 나중에 골라도 그 작업을 선택하고 Ctrl+L 로 허용할 수 있습니다."


def _env_confirm_label(ready: bool, enter_blocked: bool = False) -> str:
    how = "클릭" if enter_blocked else "Enter"
    return f"정말 허용 ({how})" if ready else f"정말 허용 ({ENV_PROMPT_ARM_SEC:g}초 후 {how})"


def _env_confirm_hint(ready: bool, enter_blocked: bool = False) -> str:
    if enter_blocked:
        return ("Enter 가 너무 빨리 눌려 이번 확인에서는 Enter 로 허용하지 않습니다. "
                + ("[정말 허용] 을 클릭하거나" if ready else f"{ENV_PROMPT_ARM_SEC:g}초 뒤 켜지는 [정말 허용] 을 클릭하거나")
                + " a 를 다시 눌러 확인을 새로 시작하세요. 다른 키나 Esc 를 누르면 취소합니다.")
    if ready:
        return "한 번 더 확인합니다: Enter 를 누르거나 [정말 허용] 을 클릭하면 허용합니다. 다른 키나 Esc 를 누르면 취소합니다."
    return (f"한 번 더 확인합니다: {ENV_PROMPT_ARM_SEC:g}초 뒤 버튼이 켜지면 Enter 나 클릭으로 허용합니다 "
            "(그 전에 Enter 를 누르면 이번 확인에서는 Enter 로 허용할 수 없습니다). 다른 키나 Esc 를 누르면 취소합니다.")


class EnvPromptScreen(ModalScreen[str | None]):
    """작업이 .env 허용을 기다리며 끝났을 때 묻는 작은 창. 결과: 'allow'(허용하고 이어서) / 'view'(작업 보기) / None(나중에).

    실수 키 한 번으로는 허용되지 않게 한다. 시간은 모두 입력 이벤트가 생긴 시각으로 판단한다 (_event_clock).
    - 창이 뜬 뒤 ENV_PROMPT_ARM_SEC 안에 생긴 키·클릭은 버린다 (창이 뜨기 전에 쳐 둔 키, 다시 치기 시작한 첫 글자).
    - 허용은 두 단계다: a(한글 자판 ㅁ) 또는 [허용] 클릭 → 버튼이 흐린 [정말 허용 (1초 후 Enter)] 로 바뀌고, 1초 뒤
      [정말 허용 (Enter)] 로 켜진다. 켜진 뒤의 Enter·클릭만 허용한다.
    - 켜지기 전에 Enter 가 한 번이라도 들어오면 그 확인 단계에서는 Enter 로 허용하지 않는다 (버튼은 [정말 허용 (클릭)] 으로
      켜지고 클릭은 받는다). Enter 로 허용하려면 a 를 다시 눌러 확인을 새로 시작한다. a 다음 Enter 를 꾹 누르면 키 반복이
      시작되기까지의 지연이 1초를 넘을 수 있어(OS 설정) 시간을 다시 세는 것만으로는 막지 못한다. ㅁ 이 조합 중이었다가
      Enter 와 거의 같이 들어와도 확인은 풀리지 않는다 (a 를 다시 누르면 된다). 다른 글자 키·Esc 는 확인을 취소한다.
    - 확인을 취소한 직후 ENV_PROMPT_ARM_SEC 안의 Enter 는 '나중에' 로 받지 않는다 (확인하려던 Enter 로 창이 닫히지 않게).
    - 버튼은 키보드 포커스를 받지 않는다 (마우스로만 누른다): 방향키·Tab 으로 [허용] 에 가서 Enter 로 허용하는 길이 없다.
    - 한 번 고르면(닫히는 중) 그 뒤에 들어온 키·클릭은 버린다.
    키는 바인딩이 아니라 이 화면의 on_key 에서 모두 처리하고 멈춘다 (앱의 Tab 등 일반 바인딩으로 새지 않게).
    """

    def __init__(self, job: Job, where: str) -> None:
        super().__init__()
        self.job_id = job.id
        self.finished_at = job.finished_at
        self._where = printable(where)
        first = printable(job.prompt).strip().splitlines()
        title = first[0] if first else ""
        self._title = title if len(title) <= 60 else title[:60] + "…"
        self._excerpt = _env_need_excerpt(job.result)
        self._shown_at: float | None = None  # 창이 뜬 시각 (_event_clock)
        self._confirm_at: float | None = None  # 두 번째 확인 단계에 들어가게 한 입력의 시각 (None: 첫 단계)
        self._enter_blocked = False  # 이번 확인 단계에서 켜지기 전 Enter 가 들어왔다: Enter 로는 허용하지 않는다 (클릭만)
        self._cancelled_at: float | None = None  # 확인을 취소한 입력의 시각
        self._ready_timer = None
        self._decided = False

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(f"작업 #{self.job_id} 가 .env 읽기 허용을 기다립니다"), id="dialog-title")
            yield Label(Text(f"위치: {self._where or '-'} · 제목: {self._title}"), id="env-prompt-job")
            if self._excerpt:  # 에이전트가 쓴 글: 대괄호가 markup 으로 해석되지 않게 Text 로 그린다 (제어 문자는 걸렀다)
                yield Label(Text(self._excerpt), id="env-prompt-reason")
            yield Label("이 작업(세션)에만 적용됩니다. 읽은 내용은 에이전트의 모델(Claude·Codex)로 전달됩니다.", classes="hint")
            with Horizontal(id="dialog-buttons"):
                yield _UnfocusableButton(_ENV_ALLOW_LABEL, variant="warning", id="allow")
                yield _UnfocusableButton("작업 보기 (v)", id="view")
                yield _UnfocusableButton("나중에 (Esc)", variant="primary", id="later")
            yield Label(_ENV_KEYS_HINT, classes="hint", id="env-prompt-keys")

    def on_mount(self) -> None:
        self._shown_at = _event_clock()

    @property
    def confirming(self) -> bool:
        return self._confirm_at is not None

    @staticmethod
    def _within(since: float | None, at: float) -> bool:
        """at 이 since 뒤 ENV_PROMPT_ARM_SEC 안인가 (since 가 없으면 False)."""
        return since is not None and at - since < ENV_PROMPT_ARM_SEC

    def _too_early(self, at: float) -> bool:
        return self._shown_at is None or self._within(self._shown_at, at)

    def _close(self, value: str | None) -> None:
        if self._decided:
            return
        self._decided = True
        self._stop_ready_timer()
        self.dismiss(value)

    def _stop_ready_timer(self) -> None:
        if self._ready_timer is not None:
            self._ready_timer.stop()
            self._ready_timer = None

    def _show_confirm(self, ready: bool) -> None:
        button = self.query_one("#allow", Button)
        button.label = _env_confirm_label(ready, self._enter_blocked)
        button.variant = "error"
        button.disabled = not ready  # 켜지기 전에는 흐리게 (클릭도 받지 않는다)
        self.query_one("#env-prompt-keys", Label).update(_env_confirm_hint(ready, self._enter_blocked))

    def _start_confirm(self, at: float) -> None:
        """확인 단계를 (새로) 시작한다: Enter 금지를 풀고 준비 시간을 at 부터 센다. 이전 준비 타이머는 멈춘다."""
        self._confirm_at = at
        self._enter_blocked = False
        self._stop_ready_timer()
        delay = at + ENV_PROMPT_ARM_SEC - _event_clock()
        if delay <= 0:
            self._show_confirm(True)
            return
        self._show_confirm(False)
        self._ready_timer = self.set_timer(delay, self._confirm_ready)

    def _confirm_ready(self) -> None:
        self._ready_timer = None
        if self.confirming and not self._decided:
            self._show_confirm(True)

    def _cancel_confirm(self, at: float) -> None:
        self._confirm_at = None
        self._enter_blocked = False
        self._cancelled_at = at
        self._stop_ready_timer()
        button = self.query_one("#allow", Button)
        button.label = _ENV_ALLOW_LABEL
        button.variant = "warning"
        button.disabled = False
        self.query_one("#env-prompt-keys", Label).update(_ENV_KEYS_HINT)

    def on_key(self, event: events.Key) -> None:
        event.stop()  # 앱의 일반 바인딩(Tab 등)으로 올라가지 않게. priority 바인딩(Ctrl+C 종료)은 이미 앞에서 처리됐다
        event.prevent_default()
        at = event.time
        if self._decided or self._too_early(at):
            return  # 닫히는 중이거나, 뜬 직후에 생긴 키 (창이 뜨기 전에 쳐 둔 키, 다시 치기 시작한 첫 글자)
        key = latin_key(event.key) or event.key  # 한글 자판의 ㅁ·ㅍ·ㅜ 도 a·v·n 으로
        if self.confirming:
            if key == "enter":
                if self._within(self._confirm_at, at):
                    # 켜지기 전의 Enter: 이번 확인 단계에서는 Enter 로 허용하지 않는다. 시간을 다시 세는 것만으로는
                    # Enter 를 꾹 누를 때 키 반복이 시작되기까지의 지연(OS 설정에 따라 1초 이상)을 막지 못한다.
                    if not self._enter_blocked:
                        self._enter_blocked = True
                        self._show_confirm(not self._within(self._confirm_at, _event_clock()))
                elif not self._enter_blocked:
                    self._close("allow")
                return  # 막힌 뒤의 Enter 는 무시한다 (클릭하거나 a 로 확인을 새로 시작한다)
            if key == "a":
                self._start_confirm(at)  # 확인을 새로 시작한다 (Enter 금지도 풀린다)
                return
            if key == "escape" or event.character is not None or "+" in key:
                self._cancel_confirm(at)  # 다른 글자 키·Esc: 취소
            return  # 글자가 없는 키(방향키, 수식키만 누름 등)는 그대로 둔다
        if key == "a":
            self._start_confirm(at)
        elif key == "v":
            self._close("view")
        elif key == "enter":
            if not self._within(self._cancelled_at, at):
                self._close(None)  # 확인을 막 취소한 뒤의 Enter 는 '나중에' 로 받지 않는다
        elif key in ("n", "escape"):
            self._close(None)

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button = event.button
        at = getattr(button, "clicked_at", None) or event.time
        if self._decided or self._too_early(at):
            return
        if button.id == "allow":
            if not self.confirming:
                self._start_confirm(at)
            elif not self._within(self._confirm_at, at):
                self._close("allow")
            return  # 켜지기 전에 생긴 클릭(빠른 더블클릭 등)으로는 허용하지 않는다
        self._close("view" if button.id == "view" else None)


@dataclasses.dataclass(frozen=True)
class _BundleTarget:
    """묶음·차례 메뉴를 연 때 정한 대상 (메뉴가 열린 사이 패널이 다시 그려져도 이것에 적용한다).

    패널의 묶음 메뉴는 phase(하이라이트한 묶음 줄)만, 전체 보기의 차례 메뉴는 phase 와 turn(↑↓ 로 고른 차례)을 정한다.
    """

    job_id: int | None
    phase: Phase | None = None
    turn: topics.TurnView | None = None
    revision: int = 0
    pending: object | None = None


class ColidayApp(LayoutKeysMixin, App[None]):
    TITLE = "coliday"
    CSS = """
    #left { width: 3fr; }
    #key-hint { height: 1; padding: 0 1; color: $text-muted; }
    #projects { height: auto; max-height: 8; border: round $success; }
    #jobs { height: 2fr; border: round $primary; }
    #timeline { height: 3fr; border: round $secondary; }
    #timeline Markdown { margin: 0; padding: 0; }
    /* 내 질문은 왼쪽 굵은 막대(▌), AI 보고는 들여쓴다 (묶음 패널과 같은 구분) */
    #timeline .ask { border-left: thick $accent; padding: 0 1; margin-top: 1; }
    #timeline .ask.-first { margin-top: 0; }
    #timeline .ai-head { padding-left: 4; margin-top: 1; }
    #timeline .ai-report { padding-left: 4; }
    .folder-line:hover { background: $primary; color: $text; }
    .timeline-more { color: $accent; text-style: bold; margin-top: 1; }
    .timeline-more:hover, .timeline-more:focus { background: $primary; color: $text; }
    #artifacts { height: auto; padding: 0 1; background: $boost; color: $text-muted; text-style: underline; display: none; }
    #artifacts.-shown { display: block; }
    #artifacts.-has { color: $success; }
    #artifacts:hover { background: $primary; color: $text; }
    #env-access { height: auto; padding: 0 1; background: $boost; color: $text-muted; display: none; }
    #env-access.-shown { display: block; }
    #env-access.-needed { background: $warning; color: $background; text-style: bold; }
    #env-access.-allowed { color: $success; }
    #env-access:hover { background: $primary; color: $text; }
    #right { width: 2fr; }
    /* 묶음 패널과 변경 사항은 반씩, 포커스가 있는 쪽이 3배로 커진다 (따로 확대 키 없이) */
    #bundle { height: 1fr; min-height: 3; border: round $accent; display: none; }
    #bundle.-shown { display: block; }
    #diff-pane { height: 1fr; border: round $accent; }
    #right.-bundle-focus #bundle { height: 3fr; }
    #right.-diff-focus #diff-pane { height: 3fr; }
    /* 여러 줄 입력: 내용만큼 자라다 max-height 에서 멈추고 안에서 스크롤한다 (좌우 테두리 없음: 아래 compose 주석) */
    #chat, #chat:focus { height: auto; min-height: 3; max-height: 8; padding: 0 1; border-left: none; border-right: none; }
    #prompt, #prompt:focus { max-height: 10; border-left: none; border-right: none; }
    #projects:focus-within, #jobs:focus-within, #timeline:focus, #bundle:focus, #diff-pane:focus-within { border: round $warning; }
    NewJobScreen, AddProjectScreen, ModelScreen, TeamScreen, RoleEditScreen, ConfirmScreen, ListMenuScreen, NameScreen,
    BundleScreen, EnvPromptScreen {
        align: center middle;
    }
    #bundle-view { width: 92%; height: 92%; padding: 0 1; border: thick $primary; background: $surface; }
    #bv-turns { height: 1fr; margin-top: 1; }
    #bv-more { margin: 0 0 1 0; }
    .turn-block { height: auto; padding: 0 1 1 0; border-bottom: solid $panel; }
    .turn-block:focus { background: $boost; }
    .turn-block .ask { border-left: thick $accent; padding: 0 1; margin-top: 1; }
    .turn-block .ai-head { padding-left: 4; margin-top: 1; }
    .turn-block .ai-body, .turn-block Markdown { padding-left: 4; margin: 0; }
    #list-menu { height: auto; max-height: 20; margin-top: 1; }
    #team { width: 92%; height: 92%; padding: 0 1; border: thick $primary; background: $surface; }
    #team-table { height: auto; max-height: 12; }
    #prompts { height: 1fr; padding: 0 1; border: round $secondary; }
    #prompts:focus { border: round $warning; }
    RoleEditScreen #dialog { width: 110; max-width: 96%; height: 92%; overflow-y: hidden; }
    #role-prompt { height: 1fr; min-height: 4; margin-top: 1; }  /* 남는 높이를 다 쓴다: 낮은 터미널에서도 버튼이 보인다 */
    .model-row { height: auto; }
    .model-role { width: 16; margin-top: 2; }
    .model-row .engine { width: 22; margin-top: 1; }
    .model-row Input { width: 1fr; }
    ModelScreen #dialog { width: 96; }
    #dialog { width: 80; height: auto; max-height: 100%; overflow-y: auto; padding: 1 2; border: thick $primary; background: $surface; }
    ConfirmScreen #dialog Label { width: 100%; }  /* 긴 질문이 잘리지 않고 줄바꿈되게 */
    EnvPromptScreen #dialog { border: thick $warning; }
    EnvPromptScreen #dialog Label { width: 100%; }
    #env-prompt-job { color: $text-muted; }
    #env-prompt-reason { margin-top: 1; padding: 0 1; border-left: thick $warning; }
    #dialog Input, #dialog MultiLineInput, #dialog Checkbox, #dialog Select { margin-top: 1; }
    #local-fields, #ssh-fields, #ssh-address { height: auto; }
    #ssh-fields Input { margin-top: 0; }  /* 칸이 많다: 테두리만으로 구분해 낮은 터미널에서도 한 화면에 들어오게 */
    #ssh-fields { margin-top: 1; }
    #host { width: 1fr; }
    #port { width: 16; }
    #dialog-title { text-style: bold; }
    #dialog-buttons { height: auto; margin-top: 1; align-horizontal: right; }
    #dialog-buttons Button { margin-left: 2; }
    .hint { color: $text-muted; margin-top: 1; width: 100%; }  /* 긴 안내는 잘리지 않고 줄바꿈된다 */
    """
    BINDINGS = [
        # 글자 키는 채팅 입력에 쓰이므로 단축키는 모두 ctrl 조합이다. priority: 채팅 입력 중에도 동작한다.
        # 입력창의 줄 편집 키(ctrl+a/e/d/k/u/w)와 ctrl+m(=Enter)은 피했다.
        Binding("ctrl+n", "new_job", "새 작업", priority=True, key_display="N"),
        Binding("ctrl+o", "focus_projects", "프로젝트", priority=True, key_display="O"),
        Binding("ctrl+g", "add_project", "프로젝트 추가", priority=True, key_display="G"),
        Binding("ctrl+t", "models", "모델", priority=True, key_display="T"),
        Binding("ctrl+p", "prompts", "팀·프롬프트", priority=True, key_display="P"),
        Binding("ctrl+f", "open_artifacts", "결과물 폴더", priority=True, key_display="F"),
        Binding("ctrl+l", "env_access", ".env 허용", priority=True, key_display="L"),
        Binding("ctrl+y", "copy_timeline", "타임라인 복사", priority=True, key_display="Y"),
        # tmux 기본 접두 키(ctrl+b)와 겹친다: tmux 안에서는 ctrl+b 를 두 번 누르거나 접두 키를 바꾼다.
        # 선택한 작업이 있으면 묶음 패널로 포커스를 옮기고 묶음 메뉴를 연다 (메뉴를 닫으면 패널로 돌아온다).
        Binding("ctrl+b", "bundle_menu", "묶음", priority=True, key_display="B"),
        Binding("ctrl+s", "cancel_job", "작업 취소", priority=True, key_display="S"),
        Binding("ctrl+r", "remove_job", "작업 삭제", priority=True, key_display="R"),
        # 작업 목록에서 고른 채로 누르는 Delete (맥의 delete 는 backspace 로 들어온다). 입력 칸에서는 글자를 지우는 키라 priority 가 아니다.
        Binding("delete,backspace", "remove_listed_job", "작업 삭제", show=False),
        Binding("tab", "focus_next", "패널 이동", show=False),
        # priority 가 아니다: 목록·diff 에 포커스가 있으면 그 패널이 스스로 넘기고, 채팅 입력 중에는 타임라인을 넘긴다.
        Binding("pageup,alt+up", "timeline_scroll(-1)", "타임라인 위로", show=False),
        Binding("pagedown,alt+down", "timeline_scroll(1)", "타임라인 아래로", show=False),
        # ctrl+c 는 Textual 기본으로는 복사다. 복사는 드래그하면 바로 되므로 종료에 쓴다 (작업은 백그라운드에서 계속된다).
        Binding("ctrl+c", "quit", "종료", priority=True, key_display="C"),
        Binding("ctrl+q", "quit", "종료", show=False, priority=True, key_display="Q"),
    ]
    ENABLE_COMMAND_PALETTE = False  # 기본 명령 팔레트가 ctrl+p 를 쓴다

    def __init__(self, cfg: Config, store: Store, default_dir: str | None = None) -> None:
        super().__init__()
        self.cfg = cfg
        self.store = store
        self.default_dir = default_dir or os.getcwd()
        self.project_dir: str | None = None  # 새 작업을 시작할 프로젝트 (기타를 보는 중이면 바로 전에 고른 프로젝트)
        self.scope: str | None = None  # 보는 프로젝트 목록 줄의 키 (프로젝트 경로, scope.OTHER, 없으면 None)
        self._projects: list[tuple[str, str]] | None = None  # (경로, 표시 이름)
        self._project_rows: tuple | None = None  # 그린 프로젝트 목록 (이름들, 기타 줄 있음): 바뀌었을 때만 다시 그린다
        self._run_cells: dict[str, str] = {}  # 프로젝트 줄 키 → 그린 실행 개수 글
        self._shown_scope: str | None = None  # 작업 목록을 마지막으로 그린 프로젝트
        self._remembered: dict[str, int] = {}  # 프로젝트 줄 키 → 그 프로젝트에서 마지막으로 보던 작업 (메모리만)
        self._active: dict[int, str] | None = None  # 실행·대기 중인 작업 → 소속 (None: 아직 한 번도 세지 않음)
        self._worktrees = str(cfg.worktrees_dir)  # 작업의 소속을 계산할 때 worktree 뿌리를 찾는 기준
        self._other_cache: tuple[tuple, float, bool] | None = None  # 기타 줄 판정 (후보 레포, 유효 시각, 결과)
        self._projects_error: str | None = None
        self.selected_id: int | None = None
        self._row_snapshot: dict[str, tuple] = {}  # 줄 키(작업 번호) → 셀
        self._rows: list[Job] = []  # 지금 그린 작업 (표의 줄 번호와 같은 순서)
        self._meta: dict[int, joblist.JobMeta] = {}
        self._groups: list[joblist.JobGroup] = []
        self._turn_cache = topics.TurnCache()  # 채팅별 차례 나누기 (바뀐 채팅만 다시 읽는다)
        self._bundle_list: topics.PhaseList | None = None
        self._bundle_limits: dict[int, int] = {}  # 채팅별 패널에 보이는 묶음 수(더 보기 상태)
        self._gd_open = False  # 그룹·파생 구역을 펼쳤는가
        self._panel_prefer: str | None = None  # 다음에 그릴 때 하이라이트할 줄 id
        self._width_retry = False  # 패널 너비를 몰라 그린 뒤 다시 그리기로 했다
        self._job_ids: set[int] = set()  # 목록에 있는 작업
        self._bundle_snapshot: tuple | None = None  # 묶음 패널에 그린 것 (바뀌었을 때만 다시 그린다)
        self._bundle_job: int | None = None  # 묶음 패널을 그린 작업
        self._marked: set[int] = set()  # 작업 목록에서 Space 로 고른 작업들 (한꺼번에 삭제한다)
        self._deriving: set[int] = set()  # 지금 파생 작업을 만들고 있는 부모 (같은 부모에서 겹쳐 만들지 않게)
        self._last_event_id = 0
        self._result_shown = False
        self._result_event_seen = False
        self._last_status: str | None = None
        self._diff_text: str | None = None
        self._copied: str | None = None
        self._artifacts_text = ""
        self._env_state: tuple[bool, bool] | None = None  # (허용됨, 에이전트가 필요로 함)
        self._env_blocked: tuple[int, bool] | None = None  # (작업, .env 를 읽으려다 막힌 오류가 있는가): 매 초 이벤트를 다 읽지 않게
        self._ticks = 0
        self._typing_at = float("-inf")  # 마지막 글자 입력 시각 (monotonic): 입력 중에는 1초 갱신을 잠깐 미룬다
        self._deferred_ticks = 0  # 입력 중이라 연속으로 미룬 1초 갱신 수
        self._tick_stamp: tuple | None = None  # 지난 1초 갱신 때의 DB·목록 파일 상태: 같으면 DB 를 다시 읽지 않는다
        self._full_at = 0.0  # 이 시각(monotonic)이 지나면 DB 가 그대로여도 다 다시 읽는다
        # 타임라인 창: 긴 채팅은 최근 _TIMELINE_TURNS 차례만 위젯으로 올린다 (위젯 수만큼 키 입력·레이아웃이 느려진다).
        self._timeline_bounds: list[int] = []  # 선택한 작업의 차례 경계 (이어서 시킨 요청 이벤트 id, 시간순)
        self._timeline_hidden = 0  # 아직 올리지 않은 앞 차례 수
        self._timeline_from_id = 0  # 올린 첫 이벤트 id (0: 처음부터 다 올림)
        self._timeline_location: Widget | None = None  # 위치 줄 (앞 차례를 다 올리면 첫 요청을 그 위에 붙인다)
        self._chat_input: MultiLineInput | None = None
        # .env 허용을 기다리며 끝난 작업을 묻는 창: 같은 결과((작업, 끝난 시각))로는 한 번만 묻는다 (메모리만)
        self._env_prompted: set[tuple[int, float | None]] = set()
        self._env_queue: deque[int] = deque()  # 물어볼 작업 (한 번에 창 하나)
        self._env_queued_at: dict[int, float | None] = {}  # 대기열에 넣을 때의 끝난 시각 (그 사이 바뀌었으면 묻지 않는다)

    # ── 화면 구성 ────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal():
            with Vertical(id="left"):
                yield ProjectTable(id="projects", cursor_type="row", show_header=False)
                yield JobTable(id="jobs", cursor_type="row", zebra_stripes=True)
                yield VerticalScroll(id="timeline")
                yield ArtifactBar(id="artifacts")
                yield EnvBar(id="env-access")
            with Vertical(id="right"):
                yield BundlePanel(id="bundle")
                with VerticalScroll(id="diff-pane"):
                    yield Static("작업을 선택하세요.", id="diff")
        # 입력 칸은 화면 너비를 다 쓰고 좌우 테두리가 없다: 한글을 조합하는 동안 터미널(macOS 터미널 등)이 조합 중인 글자를
        # 커서 자리에 끼워 넣어 그 줄의 오른쪽을 밀어내는데, 오른쪽에 테두리나 다른 패널이 있으면 그것이 튀어나와 보인다.
        # 여러 줄을 붙여 넣으면 다 들어가고 Shift+Enter·Ctrl+J 로 줄을 바꾼다 (Enter 는 보내기).
        yield MultiLineInput(id="chat")
        yield Static("Enter 보내기 · Shift+Enter/Ctrl+J 줄바꿈 · 아래 단축키는 Ctrl 과 함께 (예: Ctrl+N 새 작업) · 글자는 채팅 입력으로", id="key-hint")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#jobs", DataTable)
        self._update_jobs_title()
        self._update_marks_hint()
        self.query_one("#timeline").border_title = "타임라인"
        self.query_one("#timeline").border_subtitle = "PgUp/PgDn·휠로 이전 내용 · 드래그하면 복사 · Ctrl+Y 전체 복사"
        self.query_one("#diff-pane").border_title = "변경 사항"
        self.query_one("#diff-pane").border_subtitle = "드래그하면 복사"
        for key, label in (("st", ""), ("id", "#"), ("age", "경과"), ("repo", "레포"),
                           ("prompt", "요청"), ("phase", "현재 단계")):
            table.add_column(label, key=key)
        ptable = self.query_one("#projects", ProjectTable)
        ptable.add_column("이름", key="name")
        ptable.add_column("실행", key="run")  # 실행·대기 중인 작업 수 (다른 프로젝트 것도 보이게)
        ptable.add_column("경로", key="path")
        opened = projects.normalize(self.default_dir)
        if gitops.repo_root(opened) is not None:  # TUI 를 연 레포는 자동으로 연결한다
            try:
                jobs.add_project(self.cfg, self.store, opened)
            except JobError:
                pass  # 원인은 refresh_projects 가 알린다
        self.refresh_projects(select=opened)  # 연 디렉토리가 속한 프로젝트를 고른다 (하위 폴더면 가장 가까운 상위)
        self._watch_others()
        self._notify_env_waiting()
        self.refresh_jobs()
        self._update_chat_hint()
        # 늘 프로젝트부터 고르게 한다 (프로젝트가 없어도: 제목이 'Ctrl+G 로 추가' 를 알리고, 기타 줄만 있으면 Enter 로 들어간다).
        ptable.focus()
        self.watch(self.screen, "focused", self._focus_moved)
        self.set_interval(POLL_SEC, self._tick)
        self._check_update()
        self.set_timer(20, self._check_update)  # 방금 시작한 백그라운드 확인이 끝났을 즈음 한 번 더 본다

    def _focus_moved(self, focused: Widget | None) -> None:
        """오른쪽은 묶음 패널과 변경 사항이 반씩이고, 포커스가 있는 쪽이 3배로 커진다 (대화 상자가 떠도 그대로)."""
        right = self.query_one("#right")
        bundle = focused is not None and focused.id == "bundle"
        diff = focused is not None and any(node.id == "diff-pane" for node in focused.ancestors_with_self)
        right.set_class(bundle, "-bundle-focus")
        right.set_class(diff, "-diff-focus")

    # ── 주기 갱신 ────────────────────────────────────────────
    @_while_open
    def _tick(self) -> None:
        """1초 갱신. 입력 중이면 잠깐 미루고, DB·목록 파일이 그대로면 DB 를 다시 읽는 갱신을 건너뛴다.

        건너뛰어도 경과 시간 칸, 선택한 작업의 새 이벤트·diff, 결과물 줄은 매번 본다 (DB 와 무관하게 바뀌거나 아주 가볍다).
        """
        if time.monotonic() - self._typing_at < TYPING_QUIET_SEC and self._deferred_ticks < MAX_DEFER_TICKS:
            self._deferred_ticks += 1  # 조합 중인 글자 위로 화면을 쓰지 않게. 상한이 있어 계속 쳐도 멈추지는 않는다
            return
        self._deferred_ticks = 0
        self._ticks += 1
        now = time.monotonic()
        version = self.store.data_version()  # 처음에 읽는다: 이 갱신 도중 다른 곳이 쓴 것은 다음 갱신이 본다
        stamp = self._db_stamp(version)
        full = stamp != self._tick_stamp or now >= self._full_at
        if full:
            self.refresh_projects()
        if full or self._active:
            self._watch_others()  # 실행 중 작업이 있으면 매번: worker 가 죽어도 DB 는 바뀌지 않는다 (정리는 여기서 쓴다)
        if full or self._db_stamp(version) != stamp:  # 정리(reconcile)로 이 연결이 썼다
            self.refresh_jobs()
            self._update_chat_hint()
            self._full_at = now + FULL_REFRESH_SEC
        else:
            self._refresh_ages()
        self._poll_selected()
        self._update_artifacts()
        if not self._close_stale_env_prompt():
            self._drain_env_prompt()
        self._tick_stamp = self._db_stamp(version)  # 이번 갱신에서 이 연결이 쓴 것은 이미 반영했다

    def _db_stamp(self, version: int) -> tuple:
        """1초 갱신이 다시 읽을지 정하는 값. 다른 연결의 커밋(data_version)·이 연결의 쓰기·목록 파일·보는 곳이 같으면 같다."""
        try:
            listed = self.cfg.projects_path.stat().st_mtime_ns
        except OSError:
            listed = None
        return version, self.store.local_changes(), listed, self.scope, self.selected_id

    def _refresh_ages(self) -> None:
        """작업 목록의 경과 칸만 고친다 (DB 를 읽지 않는다: 시각은 DB 가 그대로여도 흐른다)."""
        if not self._rows:
            return
        table = self.query_one("#jobs", DataTable)
        now = time.time()
        for job in self._rows:
            key = str(job.id)
            cells = self._row_snapshot.get(key)
            if cells is None:
                continue
            age = jobs.ago(now - job.last_asked)
            if cells[2] != age:
                table.update_cell(key, "age", age)
                self._row_snapshot[key] = (*cells[:2], age, *cells[3:])

    def post_display_hook(self) -> None:
        """화면을 터미널에 쓴 직후마다: 하드웨어 커서(= 터미널이 조합 중인 한글을 그리는 자리)를 입력칸의 실제 커서 칸에 둔다.

        창 크기 변경·스크롤·대화 상자 열고 닫기 등 원인과 상관없이 여기 한 곳에서 맞춘다. 같으면 아무것도 하지 않는다.
        """
        if self.is_running:
            textinput.sync_cursor(self, self.cursor_fallback)

    @property
    def cursor_fallback(self) -> Widget | str:
        """메인 화면에서 입력칸이 아닌 곳에 포커스가 있을 때 하드웨어 커서를 둘 곳 (채팅 입력). 렌더마다 찾지 않게 기억한다."""
        chat = self._chat_input
        if chat is None or not chat.is_attached:
            try:
                chat = self._chat_input = self.screen_stack[0].query_one("#chat", MultiLineInput)
            except (NoMatches, IndexError):  # 아직 구성 전·종료 중
                return "#chat"
        return chat

    @on(Input.Changed)
    @on(TextArea.Changed)
    def _typed(self) -> None:
        """어느 화면의 입력칸이든 글이 바뀌면 입력 중으로 본다 (조합 중에는 앱이 키를 받지 못해 확정 시각으로 판단한다)."""
        self._typing_at = time.monotonic()

    def _project_paths(self) -> list[str]:
        return [path for path, _ in self._projects or []]

    def _scope_name(self, key: str | None) -> str:
        if key == scopes.OTHER:
            return _OTHER_NAME
        return dict(self._projects or []).get(key or "") or (remote.name(key) if key else "")

    def _has_other(self, paths: list[str]) -> bool:
        """목록에 있는 어느 프로젝트에도 속하지 않는 작업이 있는가 (기타 줄을 보일지).

        하위 폴더만 프로젝트인 레포가 있으면 그 레포의 작업을 다 읽어야 알 수 있어 결과를 잠깐 기억한다 (매 초 읽지 않게).
        작업이 생기거나 지워지면 바로 다시 보고, 그 밖의 변화(worktree 를 만들어 위치가 정해짐)는 기억이 끝나면 반영된다.
        """
        repos = self.store.repos()
        candidates = scopes.candidate_repos(scopes.OTHER, repos, paths) if paths else repos
        if not candidates:  # 거의 언제나 여기서 끝난다 (작업은 프로젝트 안에서 시작하므로)
            return False
        key = (tuple(paths), tuple(sorted(candidates)), self.store.jobs_stamp())  # 작업이 생기거나 지워지면 다시 본다
        cached = self._other_cache
        if cached is not None and cached[0] == key and time.monotonic() < cached[1]:
            return cached[2]
        found = scopes.has_other(self.store, repos, paths, self._worktrees)
        self._other_cache = (key, time.monotonic() + _OTHER_CACHE_SEC, found)
        return found

    def refresh_projects(self, select: str | None = None) -> None:
        """목록 파일이 바뀌었으면(다른 터미널 포함) 다시 그린다.

        select 를 주면 그 줄을 고른다. 목록에 없는 위치면 그 위치를 품는 가장 가까운 프로젝트를, 그것도 없으면 첫 줄을 고른다.
        보던 줄이 사라지면(목록에서 뺐거나 기타 작업이 모두 없어짐) 첫 줄로 옮긴다.
        """
        try:
            names = jobs.project_names(self.cfg, self.store)
            self._projects_error = None
        except JobError as exc:
            names = {}
            if str(exc) != self._projects_error:  # 매 초 같은 알림을 띄우지 않는다
                self._projects_error = str(exc)
                self.notify(str(exc), severity="error", timeout=8)
        table = self.query_one("#projects", ProjectTable)
        paths = list(names)
        self._projects = list(names.items())
        if self.project_dir is not None and self.project_dir not in names:
            self.project_dir = None  # 목록에서 뺀 곳에는 새 작업을 만들지 않는다 (기타를 보는 중이면 연 디렉토리로)
        other = self._has_other(paths)
        keys = [*paths, *([scopes.OTHER] if other else [])]
        drawn = (tuple(names.items()), other)
        explicit = select is not None
        if drawn != self._project_rows:
            self._project_rows = drawn
            table.clear()
            self._run_cells = {}
            for path, name in names.items():
                missing = "" if projects.exists(path) else "  (없음)"
                table.add_row(name, "", Text(projects.display(path) + missing, style="dim"), key=path)
            if other:
                table.add_row(Text(_OTHER_NAME, style="italic"), "", Text("목록에 없는 위치의 작업", style="dim"),
                              key=scopes.OTHER)
            select = select or self.scope
        self._show_run_counts()
        if select is not None:
            if select in keys:
                key: str | None = select
            elif explicit and (found := scopes.owner(select, paths)) is not None:
                key = found
            else:
                key = keys[0] if keys else None
            if key is not None:
                table.move_cursor(row=keys.index(key))
            self._set_scope(key)
        self._show_project_title()
        self._update_jobs_title()

    def _show_run_counts(self) -> None:
        """프로젝트 줄마다 실행·대기 중인 작업 수. 바뀐 칸만 고친다 (매 초 다시 그리면 깜빡인다)."""
        if self._project_rows is None:
            return
        table = self.query_one("#projects", ProjectTable)
        counts: dict[str, int] = {}
        for where in (self._active or {}).values():
            counts[where] = counts.get(where, 0) + 1
        names, other = self._project_rows
        for key in [*(path for path, _ in names), *([scopes.OTHER] if other else [])]:
            text = f"● {counts[key]}" if counts.get(key) else ""
            if self._run_cells.get(key, "") != text:
                self._run_cells[key] = text
                table.update_cell(key, "run", Text(text, style="bold yellow"), update_width=True)

    def _watch_others(self) -> None:
        """모든 프로젝트의 실행·대기 중인 작업을 센다. 다른 프로젝트의 작업이 끝나면 알린다.

        작업 목록은 보는 프로젝트의 작업만 정리(reconcile)하므로, 죽은 worker 로 남은 다른 프로젝트의 작업도 여기서 정리한다.
        """
        paths = self._project_paths()
        active: dict[int, str] = {}
        for job in self.store.active_jobs():
            job = jobs.reconcile(self.store, job)
            if not job.is_terminal:
                active[job.id] = scopes.scope_of(job, paths, self._worktrees)
        previous, self._active = self._active, active
        for job_id in (previous or {}).keys() - active.keys():
            try:
                job = self.store.get_job(job_id)
            except KeyError:
                continue  # 지워졌다
            where = scopes.scope_of(job, paths, self._worktrees)
            if job.is_terminal and where != self.scope:  # 보고 있는 프로젝트의 작업은 목록에서 바로 보인다
                self.notify(f"{self._scope_name(where)}: 작업 #{job.id} {_FINISHED_LABEL.get(job.status, job.status)}",
                            severity="error" if job.status == "failed" else "information", timeout=6, markup=False)
            self._env_prompt_candidate(job)  # 모든 프로젝트: .env 허용을 기다리며 끝났으면 묻는다
        self._show_run_counts()

    def _set_scope(self, key: str | None) -> None:
        """보는 프로젝트를 바꾼다: 그 프로젝트의 작업만 보이고 새 작업도 거기서 시작한다. 같은 값이면 아무것도 하지 않는다."""
        if key == self.scope:
            return
        if self.scope is not None and self.selected_id is not None:
            self._remembered[self.scope] = self.selected_id  # 돌아오면 이 작업을 다시 고른다
        self.scope = key
        if key != scopes.OTHER:
            self.project_dir = key
        self._show_project_title()
        self._update_jobs_title()
        self.refresh_jobs()
        self._update_chat_hint()
        chat = self.query_one("#chat", MultiLineInput)
        if chat.value.strip():  # 글이 있으면 입력 칸의 안내(placeholder)가 보이지 않는다: 보낼 곳이 바뀐 것을 한 번 알린다
            name = self._scope_name(key)
            if self.selected_id is None and key == scopes.OTHER:
                where = f"아직 보낼 곳이 없습니다 ({name}). 작업을 고르세요"
            elif self.selected_id is not None:
                where = f"이제 #{self.selected_id}({name})에 보냅니다"
            else:
                where = f"이제 {name} 의 새 작업으로 보냅니다"
            self.notify(f"입력 중인 글은 {where}.", timeout=6, markup=False)

    def _show_project_title(self) -> None:
        table = self.query_one("#projects", ProjectTable)
        if self.scope == scopes.OTHER:
            where = self._scope_name(self.project_dir) if self.project_dir else Path(self.default_dir).name
            title = f"프로젝트 · 기타 보는 중 · 새 작업 위치: {where}"
        elif self.scope is not None:
            title = f"프로젝트 · 보는 중: {self._scope_name(self.scope)} (새 작업도 여기)"
        else:
            title = "프로젝트 · 없음 (Ctrl+G 로 추가)"
        # 제목은 markup 으로 해석되므로 대괄호를 쓰지 않는다.
        table.border_title = Text(title).markup
        table.border_subtitle = "↑↓ 고르면 그 프로젝트의 작업만 · Enter 확정 · Ctrl+G 추가 · Ctrl+E 이름 · Ctrl+X 빼기 · Ctrl+O 여기로"

    def _project_row_key(self) -> str | None:
        """프로젝트 목록 커서가 있는 줄의 키 (이벤트가 아니라 지금 표에서 읽는다: 다시 그린 뒤의 오래된 이벤트를 믿지 않는다)."""
        table = self.query_one("#projects", ProjectTable)
        if not table.row_count or not 0 <= table.cursor_row < table.row_count:
            return None
        return table.coordinate_to_cell_key(Coordinate(table.cursor_row, 0)).row_key.value

    @on(DataTable.RowHighlighted, "#projects")
    @_while_open
    def _on_project_highlight(self, event: DataTable.RowHighlighted) -> None:
        # 목록을 다시 그릴 때 쌓인 오래된 이벤트는 무시한다 (작업 목록과 같다).
        if event.row_key.value is None or event.cursor_row != event.data_table.cursor_row:
            return
        self._set_scope(self._project_row_key())

    @on(DataTable.RowSelected, "#projects")
    @_while_open
    def _on_project_chosen(self, event: DataTable.RowSelected) -> None:
        """Enter(또는 클릭)로 확정하고 작업 목록으로 넘어간다."""
        key = self._project_row_key()
        if key is None:
            return
        self._set_scope(key)
        if key == scopes.OTHER:
            self.notify("기타: 목록에 없는 위치의 작업입니다. 새 작업은 프로젝트를 고르거나 ctrl+n 으로 위치를 정하세요.")
        else:
            self.notify(f"작업 위치: {self._scope_name(key)} — ctrl+n 으로 새 작업", markup=False)
        self.query_one("#jobs", DataTable).focus()

    def action_focus_projects(self) -> None:
        self.query_one("#projects", ProjectTable).focus()

    def action_add_project(self) -> None:
        # 추가 창에서 이름을 비우면 (이미 연결된 디렉토리의) 기존 이름을 지우지 않는다.
        self.push_screen(AddProjectScreen(self.default_dir), lambda a: self._save_project(a and (a[0], a[1] or None, a[2])))

    def _real_project(self) -> str | None:
        """보는 줄이 실제 프로젝트면 그 경로. 아니면 알리고 None."""
        if self.scope == scopes.OTHER:
            self.notify("기타는 프로젝트가 아닙니다 (목록에 없는 위치의 작업을 모아 보여 줄 뿐입니다).", severity="warning")
            return None
        if self.scope is None:
            self.notify("선택된 프로젝트가 없습니다.", severity="warning")
        return self.scope

    def action_rename_project(self) -> None:
        path = self._real_project()
        if path is None:
            return
        current = dict(self._projects or []).get(path, "")
        self.push_screen(AddProjectScreen(path, current, "프로젝트 이름 바꾸기", adding=False), self._save_project)

    def _save_project(self, answer: tuple[str, str | None, str] | None) -> None:
        if not answer:
            return
        directory, name, password = answer
        try:
            added = jobs.add_project(self.cfg, self.store, directory, name, password or None)
        except JobError as exc:
            self.notify(str(exc), severity="error", timeout=8)
            return
        self.refresh_projects(select=added)
        self.notify(f"프로젝트 연결: {dict(self._projects or []).get(added, added)}")

    def action_remove_project(self) -> None:
        removed = self._real_project()
        if removed is None:
            return
        try:
            jobs.remove_project(self.cfg, self.store, removed)
        except JobError as exc:
            self.notify(str(exc), severity="error", timeout=8)
            return
        self.notify(f"목록에서 뺐습니다: {Path(removed).name} (디렉토리와 작업은 그대로)")
        self.refresh_projects()

    def _scope_jobs(self) -> list[Job]:
        """보는 프로젝트의 작업 (최근 100개)."""
        if self.scope is None:
            return []
        return scopes.scope_jobs(self.store, self.scope, self.store.repos(), self._project_paths(),
                                 worktrees=self._worktrees)

    def refresh_jobs(self, select: int | None = None) -> None:
        """보는 프로젝트의 작업 목록을 다시 그린다: 고정한 작업이 맨 위, 나머지는 최근 요청 순.

        줄 구성이 같으면 바뀐 셀만 고친다 (1초마다 다시 그리면 깜빡인다).
        보는 프로젝트가 바뀐 뒤 처음 그릴 때는 select → 그 프로젝트에서 전에 보던 작업 → 첫 줄 → 비움 순으로 고른다.
        그 밖에는 select → 보던 작업 → (보던 작업이 사라졌으면) 같은 자리 근처의 작업을 고른다.
        """
        table = self.query_one("#jobs", DataTable)
        first_draw = self._shown_scope != self.scope
        self._shown_scope = self.scope
        listed = [jobs.reconcile(self.store, j) for j in self._scope_jobs()]
        real = self.scope not in (None, scopes.OTHER)
        self._groups = self.store.list_groups(project=self.scope) if real else []
        visible = {g.id for g in self._groups}
        # 다른 프로젝트의 그룹에 든 작업이 여기 보이면 그룹이 없는 것으로 다룬다 (표시·패널·메뉴 모두 보이는 그룹 기준).
        self._meta = {  # 기록이 없는 작업은 빠져 있다 (joblist 는 기본값으로 본다)
            job_id: item if item.group_id is None or item.group_id in visible else dataclasses.replace(item, group_id=None)
            for job_id, item in self.store.job_meta().items()
        }
        # 묶음은 목록에 표시하지 않는다. 새 채팅별 단계 표는 묶음 패널과 메뉴에서만 읽는다.
        rows = joblist.ordered(listed, self._meta)
        self._rows = rows
        self._job_ids = {j.id for j in rows}
        now = time.time()
        self._marked &= self._job_ids  # 다른 곳에서 지워졌거나 다른 프로젝트로 옮긴 작업은 선택에서도 뺀다
        self._update_marks_hint()
        names = {g.id: g.name for g in self._groups}
        snapshot = {str(j.id): self._row(j, now, j.id in self._marked, self._meta, names) for j in rows}
        redrawn = list(snapshot) != list(self._row_snapshot)
        old_row = table.cursor_row
        if redrawn:
            # 줄이 늘거나 줄거나 순서가 바뀌었다 (작업 추가·삭제, 고정, 이어서 시킴, 프로젝트 바꿈): 다시 그린다.
            table.clear()
            for key, cells in snapshot.items():
                table.add_row(*cells, key=key)
        else:
            columns = ("st", "id", "age", "repo", "prompt", "phase")
            for key, cells in snapshot.items():
                old = self._row_snapshot[key]
                for col, (a, b) in zip(columns, zip(old, cells)):
                    if a != b:
                        table.update_cell(key, col, b)
        self._row_snapshot = snapshot
        keys = list(snapshot)
        if first_draw:
            target = select
            if target is None:
                remembered = self._remembered.get(self.scope or "")
                target = remembered if remembered in self._job_ids else None
            if target is not None and str(target) in snapshot:
                self._move_to_row(keys.index(str(target)))
            elif keys:
                self._move_to_row(0)
            else:
                self._clear_selection()
        else:
            target = select if select is not None and str(select) in snapshot else self.selected_id
            key = str(target) if target is not None else None
            if key in snapshot:
                row = keys.index(key)
                if redrawn or table.cursor_row != row:
                    table.move_cursor(row=row)
                if target != self.selected_id:
                    self.select_job(target)
            elif redrawn:
                # 보던 작업이 사라졌다 (다른 터미널에서 지운 경우 포함): 같은 자리 근처의 작업을 보여준다.
                self._clear_selection()
                if keys:
                    row = min(old_row, len(keys) - 1)  # 지운 자리의 작업 (마지막이었으면 그 위)
                    table.move_cursor(row=row)
                    self.select_job(rows[row].id)
        if not rows:
            # 문자열은 markup 으로 해석돼 [n] 이 사라진다
            if self.scope == scopes.OTHER or self.scope is None:
                text = "아직 작업이 없습니다. 아래 입력창에 시킬 일을 쓰고 Enter 를 누르세요."
            else:
                text = f"이 프로젝트({self._scope_name(self.scope)})에는 아직 작업이 없습니다. 아래 입력창에 시킬 일을 쓰고 Enter 를 누르세요."
            self.query_one("#diff", Static).update(Text(text))
        self.refresh_bundle()

    @staticmethod
    def _row(
        job: Job, now: float, marked: bool = False,
        meta: dict[int, joblist.JobMeta] | None = None, group_names: dict[int, str] | None = None,
    ) -> tuple:
        """작업 목록 한 줄. 요청 칸 앞에 📌 고정, ↳#부모, ▣그룹 표시를 붙인다 (group_names 는 보이는 그룹만)."""
        style = _STATUS_STYLE.get(job.status, "")
        status = Text("✔" if marked else " ", style="bold yellow")  # 선택 표시는 늘 한 칸을 차지한다 (열 너비가 변하지 않게)
        status.append(_LIST_ICON.get(job.status, "?"), style=style)
        prompt: str | Text = jobs.one_line(job.prompt, 40)
        item = (meta or {}).get(job.id)
        marks: list[str] = []
        if item is not None:
            if item.pinned:
                marks.append("📌")
            if item.parent_id is not None:
                marks.append(f"↳#{item.parent_id}")
            name = (group_names or {}).get(item.group_id) if item.group_id is not None else None
            if name is not None:
                marks.append("▣" + (name[:_GROUP_MARK_CHARS] + "…" if len(name) > _GROUP_MARK_CHARS else name))
        if marks:
            prompt = Text(" ".join(marks) + " ", style="dim").append(prompt)
        return (
            status,
            str(job.id),
            jobs.ago(now - job.last_asked),
            remote.name(job.repo),
            prompt,
            Text(jobs.one_line(job.phase, 60), style=style),
        )

    def _row_of(self, key: str) -> int | None:
        keys = list(self._row_snapshot)
        return keys.index(key) if key in keys else None

    @on(DataTable.RowHighlighted, "#jobs")
    @_while_open
    def _on_highlight(self, event: DataTable.RowHighlighted) -> None:
        # 목록을 다시 그리면 하이라이트 이벤트가 여러 번 쌓인다. 현재 커서와 다른 오래된 이벤트는 무시하고,
        # 작업은 이벤트가 아니라 지금 커서에서 읽는다 (다시 그린 뒤 같은 줄 번호에 다른 작업이 올 수 있다).
        if event.row_key.value is None or event.cursor_row != event.data_table.cursor_row:
            return
        row = event.data_table.cursor_row
        if 0 <= row < len(self._rows):
            self.select_job(self._rows[row].id)

    def _move_to_row(self, row: int) -> None:
        self.query_one("#jobs", DataTable).move_cursor(row=row)
        self.select_job(self._rows[row].id)

    def _clear_selection(self) -> None:
        self.selected_id = None
        self._diff_text = None
        self._timeline_hidden = 0
        self._timeline_location = None
        log = self.query_one("#timeline")
        log.remove_children()
        log.border_title = "타임라인"
        self.query_one("#diff-pane").border_title = "변경 사항"
        self.query_one("#diff", Static).update("작업을 선택하세요.")
        self._update_chat_hint()
        self._update_artifacts()
        self.refresh_bundle()

    def select_job(self, job_id: int) -> None:
        if job_id == self.selected_id:
            return
        self.selected_id = job_id
        self._last_event_id = 0
        self._result_shown = False
        self._last_status = None
        self._diff_text = None
        self._env_blocked = None
        log = self.query_one("#timeline", VerticalScroll)
        log.remove_children()
        self.call_after_refresh(log.scroll_end, animate=False)  # 최신 내용부터 보여준다. 이전 내용은 위로 올려 본다
        job = self.store.get_job(job_id)
        # 타임라인은 최근 차례만 올리므로 '보고 이벤트가 있었는가'는 이벤트를 읽어 보며 알 수 없다: 따로 묻는다.
        self._result_event_seen = self.store.has_result_event(job_id)
        log.border_title = f"타임라인 #{job.id}"
        where = Text(f"위치: {job.workdir}" + (f"  (브랜치 {job.branch})" if job.branch else ""), style="dim")
        local = None if remote.is_remote(job.workdir or job.repo) else job.workdir
        location = FolderLine(where.append("  ← 클릭하면 폴더 열기"), local) if local else Static(where)
        self._timeline_location = location
        # 차례 경계: 내 질문 블록이 되는 이어서 시킨 요청 (_event_items 와 같은 기준)
        self._timeline_bounds = [
            ev.id for ev in self.store.turn_events(job_id) if ev.kind == FOLLOW_UP and turns.question_text(ev.message)
        ]
        self._timeline_hidden = max(0, len(self._timeline_bounds) + 1 - _TIMELINE_TURNS)
        self._timeline_from_id = self._timeline_bounds[self._timeline_hidden - 1] if self._timeline_hidden else 0
        if self._timeline_hidden:
            self._timeline_write(location, TimelineMore(self._more_label(), classes="timeline-more"))
            self._last_event_id = self._timeline_from_id - 1  # 첫 이벤트부터 아래로 붙인다
        else:
            first = _ask_block(job.created_at, job.prompt)
            first.add_class("-first")
            self._timeline_write(first, location)
        self.query_one("#diff-pane").border_title = f"변경 사항 #{job.id}"
        self.query_one("#diff", Static).update("diff 계산 중…")
        self._poll_selected(force_diff=True)
        self._update_chat_hint()
        self._update_artifacts()
        self.refresh_bundle()

    def _poll_selected(self, force_diff: bool = False) -> None:
        if self.selected_id is None:
            return
        try:
            job = self.store.get_job(self.selected_id)
        except KeyError:
            return
        new_events = self.store.events(job.id, after_id=self._last_event_id)
        if new_events:
            if any(ev.kind == "error" and _ENV_BLOCKED in ev.message for ev in new_events):
                self._env_blocked = (job.id, True)
            self._timeline_write(*self._event_items(job, new_events))
            self._last_event_id = new_events[-1].id
        if not job.is_terminal:
            self._result_shown = False  # 이어서 시킨 작업은 끝나면 결과를 다시 보여준다
        if job.is_terminal and not self._result_shown:
            self._result_shown = True
            summary = Text(f"\n{STATUS_ICON.get(job.status, '?')} {job.status}  {job.phase}"
                           + (f"   비용 ${job.cost_usd:.4f}" if job.cost_usd is not None else ""),
                           style=_STATUS_STYLE.get(job.status, ""))
            if job.result and not self._result_event_seen:  # 보고를 이벤트로 남기기 전에 끝난 작업
                self._timeline_write(summary, _ai_head(None), self._report(job, job.result, "ai-report"))
            else:
                self._timeline_write(summary)
        # 실행 중이면 주기적으로, 방금 끝났으면 한 번 더 diff 를 계산한다.
        just_finished = job.is_terminal and self._last_status not in (None, job.status)
        self._last_status = job.status
        if force_diff or just_finished or (not job.is_terminal and self._ticks % DIFF_EVERY_TICKS == 0):
            self._load_diff(job.id, job.workdir, job.base_commit)

    def _event_items(self, job: Job, events: list[EventRow]) -> list[Text | Widget]:
        """이벤트를 타임라인에 올릴 것으로. 연달아 온 이벤트는 한 덩어리로 묶는다 (이벤트마다 위젯을 만들면 긴 작업에서 느려진다)."""
        items: list[Text | Widget] = []
        lines: list[Text] = []
        for ev in events:
            question = turns.question_text(ev.message) if ev.kind == FOLLOW_UP else ""
            if ev.kind != RESULT and not question:
                lines.append(_event_line(ev))
                continue
            if lines:
                items.append(Text("\n").join(lines))
                lines = []
            if question:  # 사람이 이어서 시킨 요청: 내 질문 블록
                items.append(_ask_block(ev.ts, question))
                continue
            self._result_event_seen = True
            items += [_ai_head(ev.ts), self._report(job, ev.message, "ai-report")]
        if lines:
            items.append(Text("\n").join(lines))
        return items

    def _more_label(self) -> Text:
        hidden = self._timeline_hidden
        return Text(f"▲ 이전 차례 {hidden}개 더 있음 — {min(hidden, _TIMELINE_TURNS)}개 더 보기 (클릭 또는 Enter)")

    async def timeline_more(self) -> None:
        """타임라인 앞에 이전 차례를 _TIMELINE_TURNS 개 더 올린다. 보던 자리는 그대로 둔다 (위에 붙은 만큼 스크롤을 내린다)."""
        job_id = self.selected_id
        if job_id is None or not self._timeline_hidden:
            return
        log = self.query_one("#timeline", VerticalScroll)
        more = next(iter(log.query(TimelineMore)), None)
        if more is None:
            return
        try:
            job = self.store.get_job(job_id)
        except KeyError:
            return
        hi = self._timeline_from_id
        hidden = max(0, self._timeline_hidden - _TIMELINE_TURNS)
        lo = self._timeline_bounds[hidden - 1] if hidden else 0
        events = self.store.events_between(job_id, max(0, lo - 1), hi)
        widgets = [item if isinstance(item, Widget) else Static(item) for item in self._event_items(job, events)]
        # 다음 차례 덩어리가 겹치지 않게 상태를 먼저 바꾼다 (여러 번 눌러도 순서대로 붙는다).
        self._timeline_hidden, self._timeline_from_id = hidden, lo
        siblings = list(log.children)
        anchor = siblings[siblings.index(more) + 1] if siblings.index(more) + 1 < len(siblings) else None
        gap = (anchor.virtual_region.y - log.scroll_y) if anchor is not None else 0
        mounts = [log.mount_all(widgets, after=more)] if widgets else []
        if not hidden:  # 처음까지 다 올렸다: 창을 쓰지 않을 때와 같은 모양 (첫 요청 → 위치 → 이벤트)
            first = _ask_block(job.created_at, job.prompt)
            first.add_class("-first")
            location = self._timeline_location
            if location is not None and location.parent is log:
                mounts.append(log.mount(first, before=location))
            if more.has_focus:
                log.focus()
            mounts.append(more.remove())
        else:
            more.update(self._more_label())
        for awaitable in mounts:
            await awaitable  # Markdown 보고는 마운트하면서 블록을 채운다: 다 채운 뒤에 높이를 잰다

        def keep_place() -> None:
            if anchor is not None and anchor.parent is log and self.selected_id == job_id:
                log.scroll_to(y=anchor.virtual_region.y - gap, animate=False, immediate=True)

        self.call_after_refresh(keep_place)

    @_while_open
    def _check_update(self) -> None:
        """새 버전이 있으면 한 번 알리고 제목 줄에 남겨 둔다."""
        from coliday import updater

        try:
            text = updater.notice(self.cfg.update_stamp)
        except Exception:  # 알림 때문에 화면이 죽으면 안 된다
            return
        if text and not self.sub_title:
            self.sub_title = "새 버전 있음 · coliday update"
            self.notify(text, title="업데이트", timeout=10)

    def _report(self, job: Job, text: str, classes: str = "") -> Markdown:
        """팀장 보고. 적힌 경로 가운데 이 컴퓨터에 있는 것은 누르면 그 폴더가 열린다."""
        within = str(self.cfg.home) if remote.is_remote(job.workdir or job.repo) else None
        try:
            text = jobs.link_paths(text, jobs.local_workdir(self.cfg, job), within, [str(self.cfg.artifacts_dir(job.id))])
        except Exception:  # 링크를 못 만들어도 보고는 보여야 한다
            pass
        return Markdown(printable(text), open_links=False, classes=classes)  # 에이전트 보고의 터미널 제어 문자를 거른다

    @on(Markdown.LinkClicked)
    @_while_open
    def _report_link(self, event: Markdown.LinkClicked) -> None:
        event.stop()
        if "://" in event.href or event.href.startswith("mailto:"):
            self.open_url(event.href)
        else:
            self.open_path(event.href)

    def open_path(self, path: str) -> None:
        try:
            folder = jobs.open_folder(self.cfg, Path(path))
        except JobError as exc:
            self.notify(str(exc), severity="warning", timeout=6)
            return
        self.notify(f"폴더를 열었습니다: {projects.display(str(folder))}", timeout=4)

    def _timeline_write(self, *items: Text | Widget) -> None:
        log = self.query_one("#timeline", VerticalScroll)
        at_end = log.scroll_y >= log.max_scroll_y - 1  # 위로 올려 읽는 중이면 끌어내리지 않는다
        log.mount(*(item if isinstance(item, Widget) else Static(item) for item in items))
        if at_end:
            self.call_after_refresh(log.scroll_end, animate=False)

    def _update_env_bar(self) -> None:
        """선택한 작업의 .env 읽기 상태. 에이전트가 허용을 기다리거나 읽으려다 막혔으면 눈에 띄게 한다."""
        bar = self.query_one("#env-access", EnvBar)
        state: tuple[bool, bool] | None = None
        if self.selected_id is not None:
            try:
                job = self.store.get_job(self.selected_id)
            except KeyError:
                job = None
            if job is not None:
                allowed = self.store.allow_env(job.id)
                needed = not allowed and (guard.NEED_MARKER in (job.result or "") or self._env_was_blocked(job.id))
                state = (allowed, needed)
        if state == self._env_state:
            return
        was_shown = self._env_state is not None
        self._env_state = state
        bar.set_class(state is not None, "-shown")
        bar.set_class(bool(state and state[1]), "-needed")
        bar.set_class(bool(state and state[0]), "-allowed")
        if state is not None:
            allowed, needed = state
            if allowed:
                text = "🔓 .env 읽기 허용됨 (이 작업에만)  ← 클릭하면 다시 차단 (Ctrl+L)"
            elif needed:
                text = "🔒 에이전트가 .env 를 읽어야 합니다  ← 클릭하면 이 작업에만 허용 (Ctrl+L)"
            else:
                text = "🔒 .env 읽기 차단 중  ← 클릭하면 이 작업에만 허용 (Ctrl+L)"
            bar.update(Text(text))
        if was_shown != (state is not None):
            self.refresh_bindings()

    def _env_was_blocked(self, job_id: int) -> bool:
        """에이전트가 .env 를 읽으려다 막힌 적이 있는가. 작업마다 한 번만 DB 에 묻고, 그 뒤는 새 이벤트(_poll_selected)로 안다."""
        if self._env_blocked is None or self._env_blocked[0] != job_id:
            self._env_blocked = (job_id, self.store.has_event(job_id, "error", _ENV_BLOCKED))
        return self._env_blocked[1]

    def action_env_access(self) -> None:
        if self.selected_id is None:
            self.notify("선택된 작업이 없습니다.", severity="warning")
            return
        job_id = self.selected_id
        allow = not self.store.allow_env(job_id)

        def decided(yes: bool | None) -> None:
            if not yes:
                return
            try:
                message = jobs.set_env_access(self.cfg, self.store, job_id, allow)
            except (JobError, KeyError) as exc:
                self.notify(str(exc), severity="error", timeout=8)
                return
            self.notify(message, timeout=8)
            self._update_env_bar()
            self.refresh_jobs()

        if not allow:
            decided(True)  # 다시 막는 쪽은 묻지 않는다
            return
        self.push_screen(ConfirmScreen(
            f"작업 #{job_id} 에서 에이전트가 .env 파일을 읽도록 허용할까요?\n"
            "이 작업(세션)에만 적용됩니다. 읽은 내용은 에이전트의 모델(Claude·Codex)로 전달됩니다.\n"
            "실행 중이면 그 실행이 .env 때문에 멈췄을 때만 허용된 상태로 이어서 진행합니다."
        ), decided)

    # ── .env 허용을 기다리며 끝난 작업 묻기 ───────────────────
    def _env_waiting(self, job: Job) -> bool:
        """끝났고, 에이전트가 .env 허용이 필요하다고 멈췄고, 아직 허용하지 않은 작업인가."""
        return job.is_terminal and guard.NEED_MARKER in (job.result or "") and not self.store.allow_env(job.id)

    def _env_prompt_candidate(self, job: Job) -> None:
        """방금 끝난 작업이 .env 허용을 기다리면 물어볼 대기열에 넣는다. 같은 결과(끝난 시각)로는 한 번만 넣는다.

        실행 중에 .env 읽기가 막힌 것(차단 이벤트)만으로는 넣지 않는다: 에이전트는 .env 없이 할 수 있는 일을 계속한다.
        """
        key = (job.id, job.finished_at)
        if key in self._env_prompted or not self._env_waiting(job):
            return
        self._env_prompted.add(key)
        self._env_queued_at[job.id] = job.finished_at
        if job.id not in self._env_queue:
            self._env_queue.append(job.id)

    def _env_prompt_still_needed(self, job_id: int, finished_at: float | None) -> bool:
        """그 사이 지워지거나, 허용됐거나, 이어서 실행돼 끝난 시각이 바뀌었으면 False."""
        try:
            job = self.store.get_job(job_id)
        except KeyError:
            return False
        return job.finished_at == finished_at and self._env_waiting(job)

    def _drain_env_prompt(self) -> None:
        """대기열의 작업을 하나 묻는다. 입력 중이거나 다른 창이 떠 있으면 다음 1초 갱신으로 미룬다."""
        if not self._env_queue:
            return
        if time.monotonic() - self._typing_at < ENV_PROMPT_QUIET_SEC:
            return  # 계속 치고 있으면 계속 미룬다: 창은 급하지 않고 env 줄이 이미 알린다
        if len(self.screen_stack) > 1 or isinstance(self.screen, ModalScreen):
            return
        while self._env_queue:
            job_id = self._env_queue.popleft()
            finished_at = self._env_queued_at.pop(job_id, None)
            if not self._env_prompt_still_needed(job_id, finished_at):
                continue
            try:
                job = self.store.get_job(job_id)
            except KeyError:  # 방금 확인한 뒤 다른 곳에서 지웠다
                continue
            where = self._scope_name(scopes.scope_of(job, self._project_paths(), self._worktrees))
            self.push_screen(EnvPromptScreen(job, where),
                             lambda choice, job_id=job_id, finished_at=finished_at:
                             self._env_prompt_decided(job_id, finished_at, choice))
            if ENV_PROMPT_BELL:
                self.bell()
            return

    def _close_stale_env_prompt(self) -> bool:
        """떠 있는 묻는 창의 작업이 그 사이 허용·삭제·재실행됐으면 조용히 닫는다. 닫았으면 True."""
        screen = self.screen
        if not isinstance(screen, EnvPromptScreen):
            return False
        if self._env_prompt_still_needed(screen.job_id, screen.finished_at):
            return False
        screen.dismiss(None)
        try:  # 두 갱신 사이에 이어서 실행되고 또 허용을 기다리며 끝났으면 새 결과로 다시 묻는다
            self._env_prompt_candidate(self.store.get_job(screen.job_id))
        except KeyError:
            pass
        return True

    def _env_prompt_decided(self, job_id: int, finished_at: float | None, choice: str | None) -> None:
        if choice == "view":
            self._jump_to(job_id)  # 다른 프로젝트의 작업이면 그 프로젝트로 옮긴다. 허용은 env 줄·Ctrl+L 로
            return
        if choice != "allow":
            return  # 나중에: 같은 결과로는 다시 묻지 않는다
        if not self._env_prompt_still_needed(job_id, finished_at):
            try:
                job = self.store.get_job(job_id)
            except KeyError:
                self.notify(f"작업 #{job_id} 은(는) 그사이 지워졌습니다.", severity="warning", markup=False)
                return
            if self.store.allow_env(job_id):
                self.notify(f"작업 #{job_id} 은(는) 이미 .env 읽기를 허용한 상태입니다.", timeout=8, markup=False)
            elif not job.is_terminal or job.finished_at != finished_at:
                self.notify(f"작업 #{job_id} 이(가) 그사이 다시 실행돼 허용하지 않았습니다. 필요하면 그 작업을 골라 Ctrl+L.",
                            severity="warning", timeout=8, markup=False)
            return
        try:
            message = jobs.set_env_access(self.cfg, self.store, job_id, True)
        except (JobError, KeyError) as exc:
            self.notify(str(exc), severity="error", timeout=8, markup=False)
            return
        self.notify(message, timeout=8, markup=False)
        self._update_env_bar()
        self.refresh_jobs()

    def _notify_env_waiting(self) -> None:
        """시작할 때 이미 .env 허용을 기다리는 작업이 있으면 한 번 알린다 (창은 띄우지 않는다)."""
        waiting = [job.id for job in self.store.list_jobs(ENV_PROMPT_STARTUP_LIMIT) if self._env_waiting(job)]
        if waiting:
            ids = ", ".join(f"#{job_id}" for job_id in sorted(waiting))
            self.notify(f"작업 {ids} 가 .env 허용을 기다립니다 (그 작업을 골라 Ctrl+L)", timeout=10, markup=False)

    def _update_artifacts(self) -> None:
        self._update_env_bar()
        bar = self.query_one("#artifacts", ArtifactBar)
        files = jobs.artifacts(self.cfg, self.selected_id) if self.selected_id is not None else []
        text = ""
        # 지금 보고 있는 작업이 결과물(사진·영상, 사용자가 확인할 파일)을 남겼을 때만 보인다. 없으면 줄도 단축키도 없다.
        if files:
            folder = projects.display(str(self.cfg.artifacts_dir(self.selected_id)))
            text = f"📁 결과물 {jobs.artifacts_summary(files)}: {folder}  ← 클릭하면 폴더 열기 (Ctrl+F)"
        if text != self._artifacts_text:
            was_shown = bool(self._artifacts_text)
            self._artifacts_text = text
            bar.update(Text(text))
            bar.set_class(bool(text), "-shown")
            bar.set_class(bool(text), "-has")
            if was_shown != bool(text):
                self.refresh_bindings()  # 하단 단축키 안내의 '결과물 폴더'도 함께 켜고 끈다

    def action_open_artifacts(self) -> None:
        if self.selected_id is None:
            self.notify("선택된 작업이 없습니다.", severity="warning")
            return
        try:
            root = jobs.open_artifacts(self.cfg, self.store, self.selected_id)
        except (JobError, KeyError) as exc:
            self.notify(str(exc), severity="warning", timeout=6)
            return
        self.notify(f"폴더를 열었습니다: {projects.display(str(root))}", timeout=4)

    def action_timeline_scroll(self, direction: int) -> None:
        log = self.query_one("#timeline", VerticalScroll)
        if direction < 0:
            log.scroll_page_up(animate=False)
        else:
            log.scroll_page_down(animate=False)

    # ── 복사 ────────────────────────────────────────────────
    def on_mouse_up(self) -> None:
        # 드래그가 끝나면 바로 복사한다. 선택 범위는 이 이벤트 처리 뒤에 확정되므로 조금 늦춘다.
        self.set_timer(0.05, self._copy_selection)

    @_while_open
    def _copy_selection(self) -> None:
        text = self.screen.get_selected_text()
        if not text:
            self._copied = None
            return
        if text == self._copied:
            return  # 선택을 그대로 둔 채 다른 곳을 클릭함
        self._copied = text
        self.copy_to_clipboard(text)
        self.notify(f"복사했습니다 ({len(text)}자)", timeout=2)

    def copy_to_clipboard(self, text: str) -> None:
        super().copy_to_clipboard(text)  # 터미널 OSC 52. macOS 기본 터미널은 지원하지 않아 pbcopy 도 쓴다.
        if sys.platform == "darwin":
            _pbcopy(text)

    @work(thread=True, exclusive=True, group="diff")
    def _load_diff(self, job_id: int, workdir: str, base: str | None) -> None:
        if not workdir or not (remote.is_remote(workdir) or Path(workdir).is_dir()):
            self.call_from_thread(self._show_diff, job_id, "작업 디렉토리가 없습니다. 정리됐거나 아직 만들어지지 않았습니다.", True)
            return
        try:
            text = gitops.diff(workdir, base)
        except gitops.GitError as exc:
            self.call_from_thread(self._show_diff, job_id, f"diff 를 계산할 수 없습니다: {exc}", True)
            return
        self.call_from_thread(self._show_diff, job_id, text, False)

    @_while_open
    def _show_diff(self, job_id: int, text: str, is_message: bool) -> None:
        if job_id != self.selected_id or text == self._diff_text:
            return  # 다른 작업으로 옮겼거나 바뀐 게 없으면 스크롤을 건드리지 않는다
        self._diff_text = text
        widget = self.query_one("#diff", Static)
        if is_message:
            widget.update(Text(text, style="dim"))
        elif not text.strip():
            widget.update("변경 사항이 없습니다.")
        else:
            if len(text) > MAX_DIFF_CHARS:
                text = text[:MAX_DIFF_CHARS] + f"\n… (너무 길어 잘랐습니다. coliday diff {job_id} 로 전체 보기)"
            widget.update(_diff_renderable(text))

    # ── 동작 ────────────────────────────────────────────────
    def action_new_job(self, derive: bool = False, derive_from: int | None = None) -> None:
        # 작업 목록에서 작업을 고른 상태면 그 작업에서 파생할 수 있다 (기본은 꺼짐). 목록 정리 메뉴는 연 때의 작업을 넘긴다.
        parent = self.selected_id if derive_from is None else derive_from
        self.push_screen(NewJobScreen(self.project_dir or self.default_dir, parent, derive), self._start_job)

    def _start_job(self, answer: tuple | None) -> bool:
        """시작했으면 True (파생 작업은 백그라운드에서 만들기 시작했으면). answer 는 (요청, 디렉토리, worktree 없이[, .env 허용[, 파생할 부모]]).

        채팅 입력으로 시작한 작업은 .env 읽기를 허용하지 않는다 (허용은 새 작업 창에서만 켠다).
        """
        if not answer:
            return False
        prompt, directory, no_worktree, allow_env, parent = (*answer, *(False, None)[len(answer) - 3:])
        if parent is not None:
            return self._derive(parent, prompt, allow_env)
        try:
            launched = jobs.launch(
                self.cfg, self.store, prompt, directory, no_worktree=no_worktree, allow_env=allow_env,
            )
        except NotARepoError:
            # 배포 폴더처럼 git 저장소가 아닌 곳: 막지 않고, 직접 고치게 되는 것을 알린 뒤 물어본다.
            def decided(yes: bool | None) -> None:
                chat = self.query_one("#chat", MultiLineInput)
                if yes and self._start_job((prompt, directory, True, allow_env)) and chat.value.strip() == prompt.strip():
                    chat.value = ""

            self.push_screen(ConfirmScreen(
                f"git 저장소가 아닙니다: {directory}\n"
                "worktree 없이 이 폴더에서 직접 작업할까요?\n"
                "에이전트가 이 폴더의 파일을 바로 고칩니다. 변경 내용(diff)을 볼 수 없고 되돌릴 수도 없습니다."
            ), decided)
            return False
        except (JobError, gitops.GitError) as exc:
            self.notify(str(exc), severity="error", timeout=8)
            return False
        self._show_started(launched)
        return True

    def _derive(self, parent: int, prompt: str, allow_env: bool) -> bool:
        """파생 작업을 백그라운드에서 만든다. 부모 worktree 스냅샷(서버면 최대 120초) 동안 화면이 멈추지 않게 한다.

        Textual 의 thread 워커는 asyncio 기본 executor 에서 돌아 앱이 끝날 때 끝나기를 기다린다 (종료가 멈춘다).
        그래서 데몬 스레드로 돌린다. 앱이 먼저 끝나면 결과는 버린다 (만든 작업은 worker 가 이어서 실행한다).
        """
        if parent in self._deriving:
            self.notify(f"#{parent} 에서 파생 작업을 이미 만드는 중입니다.", severity="warning")
            return False
        self._deriving.add(parent)
        self.notify(f"파생 작업을 만드는 중… (#{parent} 에서)", timeout=10)
        threading.Thread(
            target=self._derive_in_thread, args=(parent, prompt, allow_env), name=f"derive-{parent}", daemon=True,
        ).start()
        return True

    def _derive_in_thread(self, parent: int, prompt: str, allow_env: bool) -> None:
        # sqlite3 연결은 스레드를 넘겨 쓰지 않는다: 이 스레드에서 따로 열고 닫는다.
        try:
            store = Store(self.cfg.db_path)
            try:
                launched = jobs.derive(self.cfg, store, parent, prompt, allow_env=allow_env)
            finally:
                store.close()
        except (JobError, gitops.GitError) as exc:
            self._from_thread(self._derive_failed, parent, str(exc))
        except Exception as exc:  # 예상하지 못한 오류도 화면에 알리고 앱은 살린다
            self._from_thread(self._derive_failed, parent, f"파생 작업을 만들지 못했습니다: {exc!r}")
        else:
            self._from_thread(self._derive_done, parent, launched)

    def _from_thread(self, callback: Callable[..., None], *args: object) -> None:
        if not self.is_running:  # 앱이 이미 끝났다: 닫힌 루프에 보내지 않는다
            return
        try:
            self.call_from_thread(callback, *args)
        except RuntimeError:  # 그사이 앱이 끝났다
            pass

    @_while_open
    def _derive_failed(self, parent: int, message: str) -> None:
        self._deriving.discard(parent)
        self.notify(message, severity="error", timeout=8)

    @_while_open
    def _derive_done(self, parent: int, launched: jobs.Launched) -> None:
        self._deriving.discard(parent)
        self._show_started(launched, parent)

    def _show_started(self, launched: jobs.Launched, parent: int | None = None) -> None:
        """시작한 작업을 알리고 목록에서 고른다. 새 작업은 그 작업이 속한 프로젝트로 옮겨 고른다.

        파생 작업은 백그라운드에서 만드는 동안 다른 프로젝트로 옮겼을 수 있다: 그때는 화면을 옮기지 않고 알리기만 한다.
        """
        for w in launched.warnings:
            self.notify(w, severity="warning", timeout=8)
        self.refresh_projects()  # 직접 입력한 디렉토리도 연결된다: 그 줄을 먼저 그린다
        # launched.project 가 아니라 계산한 소속으로 (목록에 넣지 못했거나 하위 폴더를 연결한 경우도 맞게).
        where = scopes.scope_of(launched.job, self._project_paths(), self._worktrees)
        started = f"작업 #{launched.job.id} 시작" + (f" (#{parent} 에서 파생)" if parent is not None else "")
        if parent is not None and where != self.scope:
            self.notify(f"{started} — 프로젝트 {self._scope_name(where)}", timeout=8, markup=False)
            return
        self.notify(started)
        self._remembered[where] = launched.job.id  # 그 프로젝트로 옮기면 처음부터 이 작업을 고른다
        self.refresh_projects(select=where)
        self.refresh_jobs(select=launched.job.id)
        row = self._row_of(str(launched.job.id))
        if row is not None:
            self.query_one("#jobs", DataTable).move_cursor(row=row)
        self.select_job(launched.job.id)

    # ── 채팅 입력 ────────────────────────────────────────────
    def on_key(self, event: events.Key) -> None:
        """메인 화면에서는 어디에 포커스가 있든 글자를 치면 채팅 입력으로 들어간다."""
        if len(self.screen_stack) > 1:
            return  # 대화 상자가 떠 있을 때는 그쪽 입력이다
        chat = self.query_one("#chat", MultiLineInput)
        table = self.query_one("#jobs", DataTable)
        if event.key == "escape" and (self.focused is chat or self.focused is self.query_one("#bundle", BundlePanel)):
            table.focus()
            event.stop()
        elif event.key == "space" and self.focused is table:
            self._toggle_mark()  # 글자가 아니라 선택이다 (채팅 입력으로 넘기지 않는다)
            event.stop()
        elif event.key == "escape" and self.focused is table and self._marked:
            self._marked.clear()
            self.refresh_jobs()
            event.stop()
        elif event.is_printable and event.character and not isinstance(self.focused, (Input, TextArea)):
            chat.focus()
            chat.insert_text_at_cursor(event.character)
            event.stop()

    @on(DataTable.RowSelected, "#jobs")
    @_while_open
    def _on_job_chosen(self, event: DataTable.RowSelected) -> None:
        self.query_one("#chat", MultiLineInput).focus()

    def on_paste(self, event: events.Paste) -> None:
        """메인 화면에서 입력칸이 아닌 곳에 포커스가 있을 때 붙여 넣으면 채팅 입력으로 넣는다 (글자 입력과 같다).

        입력칸에 포커스가 있으면 그 칸이 먼저 받아 멈추므로 여기까지 오지 않는다. 대화 상자 위에서는 넘기지 않는다.
        """
        if len(self.screen_stack) > 1 or isinstance(self.focused, (Input, TextArea)):
            return
        chat = self.query_one("#chat", MultiLineInput)
        chat.focus()
        chat.paste_text(event.text)
        event.stop()

    @on(MultiLineInput.Submitted, "#chat")
    def _chat_submitted(self, event: MultiLineInput.Submitted) -> None:
        prompt = event.value.strip()
        if not prompt:
            return
        if self.selected_id is None and self.scope == scopes.OTHER:  # 기타는 위치가 아니다: 어디에 만들지 모른다
            self.notify("기타에서는 새 작업을 시작할 수 없습니다. 프로젝트를 고르거나 ctrl+n 으로 위치를 정하세요.",
                        severity="warning")
            return
        if self.selected_id is None:  # 아직 작업이 없으면 고른 프로젝트에서 새 작업으로 시작한다
            sent = self._start_job((prompt, self.project_dir or self.default_dir, False))
        else:
            sent = self._continue_selected(prompt)
        if sent:
            event.input.clear()  # 보내지 못했으면 쓴 내용을 남겨 둔다

    def _continue_selected(self, prompt: str) -> bool:
        try:
            job = jobs.reconcile(self.store, self.store.get_job(self.selected_id))
        except KeyError:
            self.notify("선택한 작업이 삭제됐습니다.", severity="warning")
            return False
        try:
            launched = jobs.continue_job(self.cfg, self.store, job.id, prompt)
        except (JobError, gitops.GitError) as exc:
            self.notify(str(exc), severity="error", timeout=8)
            return False
        for w in launched.warnings:
            self.notify(w, severity="warning", timeout=8)
        if launched.queued:
            self.notify(f"작업 #{job.id} 이(가) 실행 중이라 대기시켰습니다. 지금 실행이 끝나면 이어서 전달됩니다.", timeout=6)
        self.refresh_jobs()
        self._poll_selected()
        timeline = self.query_one("#timeline", VerticalScroll)
        self.call_after_refresh(timeline.scroll_end, animate=False)  # 보낸 요청이 보이게 맨 아래로
        return True

    def _update_chat_hint(self) -> None:
        chat = self.query_one("#chat", MultiLineInput)
        if self.selected_id is None and self.scope == scopes.OTHER:
            hint = "기타에서는 새 작업을 시작할 수 없습니다 — 작업을 고르거나 프로젝트를 고르세요   ·   새 작업은 ctrl+n"
        elif self.selected_id is None:
            where = dict(self._projects or []).get(self.project_dir or "", Path(self.default_dir).name)
            hint = f"새 작업으로 시킬 일 (Enter) — 위치: {where}"
        else:
            try:
                running = not self.store.get_job(self.selected_id).is_terminal
            except KeyError:
                return
            hint = (f"작업 #{self.selected_id} 실행 중 — 지금 보내면 이 실행이 끝난 뒤 이어서 전달됩니다 (Enter)" if running
                    else f"작업 #{self.selected_id} 에 이어서 시킬 일 (Enter)   ·   새 작업은 ctrl+n")
        if chat.placeholder != hint:
            chat.placeholder = hint

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # 메인 화면 단축키는 priority 라 대화 상자 안에서도 잡힌다. 대화 상자가 떠 있으면 막는다.
        if action in _MAIN_ACTIONS and len(self.screen_stack) > 1:
            return False
        if action == "open_artifacts" and not self._artifacts_text:
            return False  # 이 작업에 결과물이 없으면 단축키도 하단 안내도 없다
        if action == "env_access" and self._env_state is None:
            return False  # 선택한 작업이 없다
        return True

    def action_models(self) -> None:
        try:
            agents = team.load_agents(self.cfg.agents_override, team.load_custom(self.cfg.team_path))
            models = team.load_models(self.cfg.models_path)
        except (OSError, ValueError) as exc:
            self.notify(f"모델 설정을 읽을 수 없습니다: {exc}", severity="error", timeout=8)
            return

        def done(answer: dict[str, str] | None) -> None:
            if answer is None:
                return
            try:
                updated = models
                for role, name in answer.items():
                    jobs.check_codex(self.cfg, name)
                    updated = team.with_model(updated, agents, role, name or None)
                team.save_models(self.cfg.models_path, updated)
            except (OSError, ValueError, JobError) as exc:
                self.notify(str(exc), severity="error", timeout=8)
                return
            self.notify("모델 설정을 저장했습니다. 다음 실행부터 적용됩니다.")

        self.push_screen(ModelScreen(agents, models), done)

    def action_prompts(self) -> None:
        self.push_screen(TeamScreen(self.cfg))

    def _selected_job(self) -> Job | None:
        if self.selected_id is None:
            self.notify("선택된 작업이 없습니다.", severity="warning")
            return None
        return self.store.get_job(self.selected_id)

    def action_cancel_job(self) -> None:
        job = self._selected_job()
        if job is None:
            return
        if job.is_terminal:
            self.notify(f"작업 #{job.id} 은(는) 이미 종료됐습니다.")
            return

        def done(ok: bool | None) -> None:
            if ok and jobs.cancel(self.store, self.store.get_job(job.id), self.cfg):
                self.notify(f"작업 #{job.id} 취소했습니다.")
                self.refresh_jobs()

        self.push_screen(ConfirmScreen(f"작업 #{job.id} 을(를) 취소할까요?"), done)

    def action_remove_listed_job(self) -> None:
        if self.focused is self.query_one("#jobs"):  # 프로젝트 목록 등 다른 곳에서 누른 것은 무시한다
            self.action_remove_job()

    def action_copy_timeline(self) -> None:
        """타임라인 전체를 글자로 복사한다 (화면에 보이지 않는 앞부분까지). Space 로 고른 작업이 있으면 그것들을 모두."""
        ids = sorted(self._marked) or ([self.selected_id] if self.selected_id is not None else [])
        parts = []
        for job_id in ids:
            try:
                parts.append(timeline_text(self.store, self.store.get_job(job_id)))
            except KeyError:
                continue  # 그사이 삭제됐다
        if not parts:
            self.notify("복사할 작업이 없습니다.", severity="warning")
            return
        text = "\n\n".join(parts)
        self._copied = text  # 마우스를 떼는 순간의 '선택 복사'가 이것을 덮어쓰지 않게 한다
        self.copy_to_clipboard(text)
        names = ", ".join(f"#{i}" for i in ids)
        self.notify(f"작업 {names} 의 타임라인을 복사했습니다 ({len(text.splitlines())}줄)", timeout=3)

    def _toggle_mark(self) -> None:
        """커서가 있는 작업을 선택하거나 선택을 푼다. 이어서 고르기 쉽게 커서를 한 줄 내린다."""
        table = self.query_one("#jobs", DataTable)
        if self.selected_id is None or not table.row_count:
            return
        self._marked ^= {self.selected_id}
        self.refresh_jobs()
        table.action_cursor_down()

    def _update_marks_hint(self) -> None:
        table = self.query_one("#jobs", DataTable)
        if self._marked:
            table.border_subtitle = f"{len(self._marked)}개 선택 · Delete 로 함께 삭제 · Esc 선택 해제 · Ctrl+B 묶음"
        else:
            table.border_subtitle = "Space 로 여러 개 선택 · Delete 삭제 · Ctrl+B 묶음"

    def _update_jobs_title(self) -> None:
        title = "작업 목록"
        if self.scope is not None:
            title += f" · {self._scope_name(self.scope)}"
        self.query_one("#jobs", DataTable).border_title = Text(title).markup  # 이름의 대괄호가 markup 으로 읽히지 않게

    # ── 묶음: 고정·그룹·파생 (오른쪽 위 묶음 패널과 ctrl+b 메뉴) ─────────────
    def refresh_bundle(self) -> None:
        """선택한 채팅의 묶음 패널을 그린다. 그린 내용이 같으면 손대지 않는다 (매 초 다시 그리면 깜빡이고 커서·스크롤을 잃는다).

        포커스는 패널을 숨길 때 패널에 있었던 경우에만 작업 목록으로 옮긴다 (숨긴 위젯의 포커스가 엉뚱한 곳으로 가지 않게).
        """
        if not self.is_running:
            return
        panel = self.query_one("#bundle", BundlePanel)
        job_id = self.selected_id
        if job_id is None:
            # 메뉴(모달)가 떠 있으면 self.focused 는 메뉴 안의 위젯이다. 패널이 놓인 화면의 포커스를 보고 옮긴다
            # (그래야 메뉴를 닫은 뒤 숨은 패널 대신 엉뚱한 창으로 가지 않고 작업 목록으로 돌아온다).
            screen = panel.screen
            if screen.focused is panel:
                screen.set_focus(self.query_one("#jobs", DataTable))
            panel.remove_class("-shown")
            self._bundle_snapshot = None
            self._bundle_job = None
            self._bundle_list = None
            return
        panel.add_class("-shown")
        width = panel.scrollable_content_region.width
        if width > 0:
            self._width_retry = False
        elif not self._width_retry:  # 처음 보일 때는 아직 너비를 모른다: 그린 뒤 한 번만 더 맞춘다 (그 뒤는 1초 갱신)
            self._width_retry = True
            self.call_after_refresh(self.refresh_bundle)
        try:
            options = self._bundle_options(job_id, width - 1 if width > 0 else 60)
        except PhaseError as exc:
            self._bundle_list = None
            options = [
                (None, Text(f"◌ 묶지 못함 · {exc}", style="bold red"), False),
                *self._group_rows(job_id),
            ]  # 메뉴 줄은 두지 않는다: 메뉴는 Ctrl+B 로 연다
        pinned = self._meta.get(job_id, joblist.JobMeta()).pinned
        view = self._bundle_list
        count = (len(view.phases) + view.more) if view is not None else 0
        title = f"묶음 · #{job_id}의 단계 {count}개" + (" · 📌 고정" if pinned else "")
        subtitle = "↑↓ 이동 · Enter·클릭 전체 보기 · Ctrl+B 메뉴"
        if self._marked:
            subtitle = f"고른 {len(self._marked)}개에 적용(메뉴) · " + subtitle
        snapshot = (job_id, view.revision if view is not None else None, tuple(options), title, subtitle)
        if snapshot == self._bundle_snapshot:
            return
        self._bundle_snapshot = snapshot
        panel.border_title = Text(title).markup
        panel.border_subtitle = subtitle
        same_job = self._bundle_job == job_id
        self._bundle_job = job_id
        old_index = panel.highlighted
        old_id = panel.get_option_at_index(old_index).id if old_index is not None and old_index < panel.option_count else None
        old_scroll = panel.scroll_y
        prefer, self._panel_prefer = self._panel_prefer, None
        panel.clear_options()
        panel.add_options([Option(text, id=key, disabled=not enabled) for key, text, enabled in options])
        ids = [key for key, _, _ in options]
        enabled = [i for i, (_, _, ok) in enumerate(options) if ok]
        if not enabled:  # 고를 수 있는 줄이 없다 (차례를 읽지 못했다는 안내뿐)
            index = None
        elif prefer is not None and prefer in ids:
            index = ids.index(prefer)
        elif same_job and old_id is not None and old_id in ids:
            index = ids.index(old_id)
        elif same_job and old_index is not None:
            start = min(old_index, len(options) - 1)  # 그 줄이 사라졌다: 같은 자리 근처
            index = next((i for i in enabled if i >= start), enabled[-1])
        else:
            index = enabled[0]
        panel.highlighted = index
        if same_job and prefer is None:
            # 다시 그리면 맨 위로 튄다: 보던 자리로 돌려놓는다 (하이라이트한 줄이 보이는 범위에서)
            panel.scroll_to(y=old_scroll, animate=False, immediate=True)
            panel.scroll_to_highlight()

    def _where_tail(self, job: Job) -> str:
        """패널에서 선택한 채팅이 아닌 작업 뒤에 붙는 표시: 목록에 있으면 '', 아니면 (목록 밖)·(기타)·(프로젝트 X)."""
        if job.id in self._job_ids:
            return ""
        where = scopes.scope_of(job, self._project_paths(), self._worktrees)
        if where == self.scope:
            return "(목록 밖)"
        if where == scopes.OTHER:
            return f"({_OTHER_NAME})"
        return f"(프로젝트 {self._scope_name(where)})"

    def _bundle_options(self, job_id: int, width: int) -> list[tuple[str | None, Text, bool]]:
        """선택한 채팅의 묶음을 처음부터 시간순으로 한 줄씩 만든다 (차례·요약은 전체 보기에서 본다)."""
        view = topics.panel_phases(
            self.store, job_id, per_phase=0,
            max_phases=self._bundle_limits.get(job_id, _BUNDLE_MAX), cache=self._turn_cache,
        )
        self._bundle_list = view
        options: list[tuple[str | None, Text, bool]] = []
        for item in view.phases:
            options.append((f"b:{item.phase.id}", self._phase_row(item, width), True))
        if view.more:
            options.append(("bundle-more", Text(f"… 묶음 {view.more}개 더 (Enter)", style="dim"), True))
        if view.loose:
            options.append(self._loose_row(view.loose, job_id, width))
        for queued in view.queued:
            options.append((None, Text(f"⏳ 대기: {turns.clip(queued, max(10, width - 10))}", style="italic yellow"),
                            False))
        if not view.phases and not view.loose and not view.queued:
            options.append((None, Text("이 채팅의 차례를 읽지 못했습니다 — 그사이 지워졌을 수 있습니다", style="dim"), False))
        options += self._group_rows(job_id)
        return options  # 메뉴 줄은 두지 않는다: 메뉴는 Ctrl+B 로 연다 (패널 아래 테두리에 안내가 있다)

    @staticmethod
    def _phase_row(item: topics.PhaseView, width: int) -> Text:
        """묶음 한 줄: '1. 이름 · 차례 N'. 너비를 넘으면 이름을 줄인다 (전체 이름은 전체 보기 제목에 있다)."""
        row = Text()
        row.append(f"{item.phase.position}. {printable(item.phase.name)}", style="bold")
        row.append(f" · 차례 {item.turn_count}", style="dim")
        row.truncate(max(8, width), overflow="ellipsis")
        return row

    def _loose_row(self, loose: tuple[topics.TurnView, ...], job_id: int, width: int) -> tuple[str, Text, bool]:
        """분류된 접두 구간 뒤의 미분류 차례를 한 줄로. Enter 를 누르면 묶음 메뉴(미분류 정리)가 열린다."""
        if any(tv.turn.active for tv in loose):
            state, style = "분류 중", "bold yellow"
        elif (self.cfg.job_dir(job_id) / "topic.log").is_file():
            state, style = "묶지 못함", "bold red"
        else:
            state, style = "묶기 전", "bold"
        row = Text()
        row.append(f"◌ {state}", style=style)
        row.append(f" · 차례 {len(loose)}", style="dim")
        row.truncate(max(8, width), overflow="ellipsis")
        return "loose", row, True

    def _group_rows(self, job_id: int) -> list[tuple[str | None, Text, bool]]:
        """그룹·파생 구역. 기본은 한 줄 요약으로 접혀 있고 → 로 펼치면 그룹 구성·부모·자식 작업 줄이 나온다."""
        b = joblist.bundle(job_id, self._meta, self._groups)
        gone_parent: int | None = None
        if b.parent is None:
            origin = self.store.origin(job_id)
            if origin is not None and origin != job_id and not self._existing([origin]):
                gone_parent = origin
        if b.group is None and b.parent is None and gone_parent is None and not b.children:
            return []
        listed = {j.id: j for j in self._rows}
        wanted = {job_id, *b.members, *b.children, *([b.parent] if b.parent is not None else [])}
        found: dict[int, Job] = {i: listed[i] for i in wanted if i in listed}
        # 목록(최근 100개) 밖이거나 다른 프로젝트의 작업만 DB 에서 한 번에 읽는다 (그사이 지워진 것은 빠진다)
        found.update(self.store.get_jobs([i for i in wanted if i not in listed]))
        parent = found.get(b.parent) if b.parent is not None else None
        parts = []
        if b.group is not None:
            parts.append(f"그룹 \"{b.group.name}\" ({len(b.members)})")
        if parent is not None or gone_parent is not None:
            parts.append(f"파생 부모 #{parent.id if parent is not None else gone_parent}")
        if b.children:
            parts.append(f"자식 {len(b.children)}")
        head = Text(("▾ " if self._gd_open else "▸ ") + " · ".join(parts), style="bold")
        options: list[tuple[str | None, Text, bool]] = [("gd", head, True)]
        if not self._gd_open:
            return options

        def recent(ids: tuple[int, ...]) -> list[Job]:
            return sorted((found[i] for i in ids if i in found), key=lambda j: (j.last_asked, j.id), reverse=True)

        def line(job: Job, lead: str, suffix: str = "", bold: bool = False) -> Text:
            text = Text(lead)
            text.append(_LIST_ICON.get(job.status, "?"), style=_STATUS_STYLE.get(job.status, ""))
            text.append(f" #{job.id} {jobs.one_line(job.prompt, 40)}", style="bold" if bold else "")
            if self._meta.get(job.id, joblist.JobMeta()).pinned:
                text.append(" 📌")
            if suffix:
                text.append(suffix)
            if tail := self._where_tail(job):
                text.append(f" {tail}", style="dim")
            return text

        def capped(items: list[Job], make: Callable[[Job], tuple[str | None, Text, bool]]) -> list:
            out = [make(job) for job in items[:_BUNDLE_MAX_LINES]]
            if len(items) > _BUNDLE_MAX_LINES:
                out.append((None, Text(f"  … 외 {len(items) - _BUNDLE_MAX_LINES}개", style="dim"), False))
            return out

        if b.group is not None:
            # 그룹 이름에 든 대괄호가 markup 으로 해석되지 않게 Text 로 만든다.
            options.append((None, Text(f"그룹: {b.group.name} ({len(b.members)})", style="bold"), False))
            options += capped(recent(b.members), lambda j: (
                f"m:{j.id}", line(j, "▶ " if j.id == job_id else "  ", bold=j.id == job_id), True))
        children = recent(b.children)
        if parent is not None or gone_parent is not None or children:
            options.append((None, Text("파생", style="bold"), False))
            if parent is not None:
                options.append((f"p:{parent.id}", line(parent, "  ↑ ", " (부모)"), True))
            elif gone_parent is not None:
                options.append((None, Text(f"  ↑ #{gone_parent} (지워짐)", style="dim"), False))
            options += capped(children, lambda j: (f"c:{j.id}", line(j, "  ↓ "), True))
        return options

    def _panel_key(self) -> str:
        option = self.query_one("#bundle", BundlePanel).highlighted_option
        return (option.id or "") if option is not None else ""

    def _show_panel(self, prefer: str | None = None) -> None:
        """펼침 상태를 바꾼 뒤 바로 다시 그린다 (prefer 줄을 하이라이트)."""
        self._panel_prefer = prefer
        self._bundle_snapshot = None
        self.refresh_bundle()

    @on(OptionList.OptionSelected, "#bundle")
    @_while_open
    def _on_bundle_chosen(self, event: OptionList.OptionSelected) -> None:
        """Enter·클릭: 묶음 줄은 전체 보기, 미분류 줄은 묶음 메뉴, 작업 줄은 그 작업으로."""
        key = event.option_id or ""
        kind, _, rest = key.partition(":")
        if key == "loose":
            self.action_bundle_menu()
        elif key == "bundle-more":
            job_id = self.selected_id
            if job_id is not None:
                self._bundle_limits[job_id] = self._bundle_limits.get(job_id, _BUNDLE_MAX) + _BUNDLE_MAX
                self._show_panel("bundle-more")
        elif kind == "b" and rest.isdigit():
            self._open_bundle_view(int(rest))
        elif key == "gd":
            self._gd_open = not self._gd_open
            self._show_panel("gd")
        elif rest.isdigit():
            self._jump_to(int(rest))

    def action_bundle_fold(self, opened: bool) -> None:
        """묶음 패널의 →/←: 그룹·파생 구역을 펼치거나 접는다 (묶음은 펼치지 않는다: Enter 로 전체 보기)."""
        key = self._panel_key()
        kind = key.partition(":")[0]
        if key == "gd" or (kind in ("m", "p", "c") and not opened):
            self._gd_open = opened
            self._show_panel("gd")

    def _open_bundle_view(self, bundle_id: int, focus: int | None = None) -> None:
        """묶음 전체 보기 창을 연다. focus 는 처음 고를 차례(turn_id). 그 묶음이 없어졌으면 알리기만 한다."""
        job_id = self.selected_id
        if job_id is None:
            return
        try:
            detail = topics.phase_detail(self.store, job_id, bundle_id)
        except (KeyError, PhaseError):
            self.notify("그 묶음은 그사이 없어졌습니다.", severity="warning")
            self._bundle_snapshot = None
            self.refresh_jobs()
            return
        view = self._bundle_list if self._bundle_job == job_id else None
        has_next = bool(view and detail.phase.position < len(view.phases) + view.more)

        def report(turn: topics.TurnView) -> Widget | None:
            if turn.turn.active or not turn.turn.report:
                return None
            widget = self._report(turn.job, turn.turn.report)
            widget.add_class("ai-report")
            return widget

        self.push_screen(BundleScreen(detail, report, focus, has_next=has_next, on_turn_menu=self._turn_menu_chosen))

    def _turn_menu_chosen(self, choice: str, target: _BundleTarget) -> None:
        """전체 보기의 차례 메뉴. 고치면 전체 보기를 닫고 그 차례가 든 묶음의 전체 보기를 새로 연다."""
        def reopen() -> None:
            screen = self.screen
            if isinstance(screen, BundleScreen):
                screen.dismiss(None)
            if target.turn is not None:
                self.call_later(self._open_view_at, target.job_id, target.turn.turn.index, target.turn.turn.turn_id)

        self._bundle_menu_chosen(choice, target, done=reopen)

    def _open_view_at(self, job_id: int | None, index: int, turn_id: int) -> None:
        """편집한 뒤: index 번째 차례가 든 묶음의 전체 보기를 그 차례에 맞춰 연다 (선택이 바뀌었으면 열지 않는다)."""
        if job_id is None or self.selected_id != job_id:
            return
        try:
            view = topics.panel_phases(self.store, job_id, per_phase=0, max_phases=10**6, cache=self._turn_cache)
        except (KeyError, PhaseError):
            return
        phase = next((item.phase for item in view.phases if item.phase.start_index <= index <= item.phase.end_index), None)
        if phase is not None:
            self._panel_prefer = f"b:{phase.id}"
            self._open_bundle_view(phase.id, turn_id)

    def _jump_to(self, job_id: int, prefer: str | None = None) -> None:
        """묶음 패널에서 고른 작업으로 간다. 포커스는 패널에 둔다 (묶인 작업을 차례로 훑어볼 수 있게).

        다른 프로젝트(또는 기타)의 작업이면 그 프로젝트로 옮겨 고른다. prefer 는 옮긴 뒤 패널에서 하이라이트할 줄 (고른 차례).
        """
        self._panel_prefer = prefer
        try:
            if job_id in self._job_ids:
                row = self._row_of(str(job_id))
                if row is not None:
                    self.query_one("#jobs", DataTable).move_cursor(row=row)
                self.select_job(job_id)
                return
            try:
                job = self.store.get_job(job_id)
            except KeyError:
                self.notify(f"작업 #{job_id} 은(는) 그사이 지워졌습니다.", severity="warning")
                self.refresh_jobs()
                return
            where = scopes.scope_of(job, self._project_paths(), self._worktrees)
            if where == self.scope:
                self.notify(f"#{job_id} 은(는) 최근 100개 밖이라 목록에 없습니다.", severity="warning")
                return
            self._remembered[where] = job_id  # 그 프로젝트로 옮기면 처음부터 이 작업을 고른다
            self.refresh_projects(select=where)
            if self.scope != where:  # 목록에 그 줄이 없다 (기타 줄이 아직 생기지 않음 등)
                self.notify(f"작업 #{job_id} 이(가) 있는 {self._scope_name(where)} 을(를) 열 수 없습니다.", severity="warning",
                            markup=False)
                return
            self.refresh_jobs(select=job_id)
            if self.selected_id == job_id:
                self.notify(f"프로젝트 {self._scope_name(where)} 로 옮겼습니다 (#{job_id}).", markup=False)
            else:  # 그 프로젝트의 최근 100개 밖이라 목록에 없다
                self.notify(f"프로젝트 {self._scope_name(where)} 로 옮겼지만 #{job_id} 은(는) 최근 100개 밖이라 목록에 없습니다.",
                            severity="warning", markup=False)
        finally:
            self._panel_prefer = None  # 옮기지 못했으면 다음에 그릴 때 엉뚱한 줄로 가지 않게

    def _selected_group(self) -> joblist.JobGroup | None:
        """선택한 작업이 든 (보이는) 그룹."""
        if self.selected_id is None:
            return None
        group_id = self._meta.get(self.selected_id, joblist.JobMeta()).group_id
        return next((g for g in self._groups if g.id == group_id), None)

    def action_bundle_rename_group(self) -> None:
        """묶음 패널의 ctrl+e: 선택한 작업이 든 그룹의 이름을 바꾼다."""
        if self.selected_id is None:
            self.notify("선택된 작업이 없습니다.", severity="warning")
            return
        group = self._selected_group()
        if group is None:
            self.notify(f"작업 #{self.selected_id} 은(는) 그룹에 들어 있지 않습니다.", severity="warning")
            return
        if self._group_left(group):
            self.push_screen(NameScreen("그룹 이름 바꾸기", group.name), lambda name: self._rename_group(group, name))

    def action_bundle_ungroup(self) -> None:
        """묶음 패널의 ctrl+x: 패널에서 하이라이트한 그룹 구성 작업을 그룹에서 뺀다."""
        panel = self.query_one("#bundle", BundlePanel)
        option = panel.highlighted_option
        key = option.id if option is not None else None
        if not key or not key.startswith("m:"):
            self.notify("그룹에서 뺄 작업을 묶음 패널의 그룹 줄에서 고르세요.", severity="warning")
            return
        targets = self._targets_left([int(key[2:])])
        if targets:
            self._put_in_group(targets, None)
        self.refresh_jobs()

    def _targets(self) -> list[int]:
        """묶음 메뉴의 대상: Space 로 고른 작업들, 없으면 선택한 작업."""
        if self._marked:
            return sorted(self._marked)
        return [self.selected_id] if self.selected_id is not None else []

    def action_bundle_menu(self) -> None:
        """ctrl+b: 묶음 패널로 포커스를 옮기고 묶음 메뉴를 연다 (메뉴를 닫으면 패널로 돌아온다)."""
        if self.selected_id is None:
            self.notify("선택된 작업이 없습니다.", severity="warning")
            return
        self.refresh_bundle()  # 패널이 보이게 (보통 이미 보인다)
        self.screen.set_focus(self.query_one("#bundle", BundlePanel))
        targets = self._targets()
        what = f"#{targets[0]}" if len(targets) == 1 else f"고른 {len(targets)}개"
        metas = [self._meta.get(i, joblist.JobMeta()) for i in targets]
        items: list[tuple[str, str, bool]] = []
        if not all(m.pinned for m in metas):
            items.append(("pin", f"고정 ({what})", True))
        if any(m.pinned for m in metas):
            items.append(("unpin", f"고정 해제 ({what})", True))
        # 그룹은 프로젝트마다 따로다. 기타는 프로젝트가 아니라 그룹을 만들거나 넣을 수 없다.
        project = self.scope if self.scope not in (None, scopes.OTHER) else None
        for group in self._groups:
            items.append((f"group:{group.id}", f"그룹에 넣기 → {group.name} ({what})", True))
        if project is None:
            items.append(("group_new", "그룹에 넣기 (기타에서는 그룹을 쓸 수 없습니다 — 프로젝트를 고르세요)", False))
        else:
            items.append(("group_new", f"그룹에 넣기 → 새 그룹… ({what})", True))
        if any(m.group_id is not None for m in metas):  # 보이는 그룹 기준 (refresh_jobs 가 다른 프로젝트 그룹은 지웠다)
            items.append(("ungroup", f"그룹에서 빼기 ({what})", True))
        items.append(("derive", f"파생 작업 만들기 (#{self.selected_id} 에서)", True))
        group = self._selected_group()
        if group is not None:
            items.append(("rename_group", f"그룹 이름 바꾸기 ({group.name})", True))
            items.append(("delete_group", f"그룹 삭제 ({group.name}, 작업은 남음)", True))
        # 평평한 목록에서는 빈 그룹으로 갈 길이 없다: 메뉴에서 지울 수 있게 한다. 개수는 모든 작업 기준 (목록 밖 포함).
        used = {m.group_id for m in self._meta.values() if m.group_id is not None}
        empty = {g.id: g for g in self._groups if g.id not in used}
        for g in empty.values():
            items.append((f"delete_empty:{g.id}", f"빈 그룹 삭제 → {g.name}", True))
        # 시간순 묶음 메뉴 대상은 선택한 채팅의 패널에서 하이라이트한 묶음 줄이다. Space 선택은 무시한다.
        target = self._bundle_target(self.selected_id)
        items += self._bundle_menu_items(target)
        # 대상은 메뉴를 연 지금 정한다: 메뉴가 열려 있는 동안 다른 화면에서 지워 1초 새로고침이 커서를 옮겨도
        # 메뉴에 적힌 작업·그룹·묶음·차례에만 적용한다.
        derive_from = self.selected_id
        self.push_screen(
            ListMenuScreen(items),
            lambda choice: self._menu_chosen(choice, targets, derive_from, group, project, empty, target),
        )

    def _existing(self, job_ids: list[int]) -> list[int]:
        """아직 있는 작업만 (메뉴·이름 창이 열려 있는 동안 다른 화면에서 지웠을 수 있다)."""
        left = []
        for job_id in job_ids:
            try:
                self.store.get_job(job_id)
            except KeyError:
                continue
            left.append(job_id)
        return left

    def _targets_left(self, targets: list[int]) -> list[int]:
        """대상 중 남은 작업. 하나도 없으면 알리고 빈 목록."""
        left = self._existing(targets)
        if not left:
            gone = ", ".join(f"#{i}" for i in targets)
            self.notify(f"작업 {gone} 이(가) 그사이 지워져 아무것도 바꾸지 않았습니다.", severity="warning", timeout=6)
        return left

    def _group_left(self, group: joblist.JobGroup) -> bool:
        if any(g.id == group.id for g in self.store.list_groups()):
            return True
        self.notify(f"그룹 '{group.name}' 이(가) 그사이 지워져 아무것도 바꾸지 않았습니다.", severity="warning",
                    timeout=6, markup=False)
        self.refresh_jobs()
        return False

    def _menu_chosen(
        self, choice: str | None, targets: list[int], derive_from: int | None, group: joblist.JobGroup | None,
        project: str | None = None, empty: dict[int, joblist.JobGroup] | None = None,
        target: _BundleTarget | None = None,
    ) -> None:
        """메뉴를 열 때 정한 대상(targets·derive_from·group·target)에 적용한다. 그사이 지워졌으면 바꾸지 않고 알린다.

        derive_from 은 메뉴를 연 때 선택한 작업이다 (파생의 대상). target 은 묶음 항목의 대상 (차례·묶음).
        """
        if not choice:
            return
        if choice in ("phase_merge", "bundle_rename", "bundle_view", "bundle_sort"):
            if target is not None:
                self._bundle_menu_chosen(choice, target)
            return
        if choice in ("pin", "unpin", "group_new", "ungroup") or choice.startswith("group:"):
            targets = self._targets_left(targets)
            if not targets:
                self.refresh_jobs()
                return
        names = ", ".join(f"#{i}" for i in targets)
        if choice in ("pin", "unpin"):
            self.store.set_pinned(targets, choice == "pin")
            self.notify(f"작업 {names} 을(를) " + ("고정했습니다." if choice == "pin" else "고정 해제했습니다."))
        elif choice.startswith("group:"):
            self._put_in_group(targets, int(choice.removeprefix("group:")))
        elif choice == "group_new":
            if project is None:
                return
            self.push_screen(NameScreen("새 그룹"), lambda name: self._new_group(targets, name, project))
            return
        elif choice == "ungroup":
            self._put_in_group(targets, None)
        elif choice == "derive":
            if derive_from is None or not self._targets_left([derive_from]):
                return
            self.action_new_job(derive=True, derive_from=derive_from)
            return
        elif choice == "rename_group" and group is not None:
            if self._group_left(group):
                self.push_screen(NameScreen("그룹 이름 바꾸기", group.name), lambda name: self._rename_group(group, name))
            return
        elif choice == "delete_group" and group is not None:
            if not self._group_left(group):
                return
            jobs.delete_group(self.store, group.id)
            self.notify(f"그룹 '{group.name}' 을(를) 지웠습니다. 들어 있던 작업은 그대로 남습니다.", markup=False)
            self.refresh_jobs()
            return
        elif choice.startswith("delete_empty:"):
            target = (empty or {}).get(int(choice.removeprefix("delete_empty:")))
            if target is None or not self._group_left(target):
                return
            if any(m.group_id == target.id for m in self.store.job_meta().values()):
                self.notify(f"그룹 '{target.name}' 에 그사이 작업이 들어가 지우지 않았습니다.", severity="warning",
                            timeout=6, markup=False)
                self.refresh_jobs()
                return
            jobs.delete_group(self.store, target.id)
            self.notify(f"빈 그룹 '{target.name}' 을(를) 지웠습니다.", markup=False)
            self.refresh_jobs()
            return
        self.refresh_jobs()

    # ── 묶음 (한 채팅 안의 연속 단계): 메뉴에서 이름과 경계를 고친다 ────────────────────
    def _bundle_target(self, job_id: int | None) -> _BundleTarget:
        """메뉴를 여는 순간 하이라이트한 묶음 줄의 phase 와 revision 을 고정한다. 묶음 줄이 아니면 묶음 항목은 쓸 수 없다."""
        view = self._bundle_list if self._bundle_job == job_id else None
        if job_id is None or view is None:
            return _BundleTarget(job_id)
        kind, _, rest = self._panel_key().partition(":")
        phase = None
        if kind == "b" and rest.isdigit():
            phase = next((item.phase for item in view.phases if item.phase.id == int(rest)), None)
        waiting = topics.pending(self.store, job_id=job_id)
        pending = next((item for item in waiting if item.job_id == job_id), None)
        return _BundleTarget(job_id, phase, None, view.revision, pending)

    def _bundle_menu_items(self, target: _BundleTarget) -> list[tuple[str, str, bool]]:
        """패널 묶음 메뉴의 묶음 단위 항목. 차례 단위 경계 편집은 전체 보기의 차례 메뉴에 있다."""
        items: list[tuple[str, str, bool]] = []
        phase = target.phase
        if phase is not None:
            items.append(("bundle_rename", f"묶음 이름 바꾸기 ({phase.name})", True))
            items.append(("bundle_view", f"묶음 전체 보기 ({phase.name}) — 차례 경계 옮기기·나누기", True))
            items.append(("phase_merge", "앞 묶음과 합치기 (앞 묶음 이름 유지)" + ("" if phase.position > 1 else " (첫 묶음입니다)"),
                          phase.position > 1))
        else:
            items.append(("phase_merge", "앞 묶음과 합치기 (묶음 줄을 고르고 메뉴를 여세요)", False))
        if target.pending is not None:
            items.append(("bundle_sort", f"이 채팅의 미분류 차례 정리 (차례 {target.pending.turns} · 기본 호출 {target.pending.calls}회)", True))
        else:
            items.append(("bundle_sort", "이 채팅의 미분류 차례 없음", False))
        return items

    def _bundle_menu_chosen(self, choice: str, target: _BundleTarget, done: Callable[[], None] | None = None) -> None:
        """묶음·차례 메뉴 항목을 메뉴를 연 때의 대상에 적용한다. done 은 고친 뒤 부른다 (전체 보기 다시 열기)."""
        if target.job_id is None:
            return
        after = done or (lambda: None)
        if choice in ("phase_previous", "phase_next") and target.turn is not None:
            direction = "previous" if choice == "phase_previous" else "next"
            if self._edit_phase(target, lambda: self.store.shift_phase_boundary(
                target.job_id, target.turn.turn.turn_id, direction, expected_revision=target.revision,
            ), f"{target.turn.turn.index}번째 차례를 " + ("앞" if direction == "previous" else "뒤") + " 묶음으로 옮겼습니다."):
                after()
        elif choice == "phase_split" and target.phase is not None and target.turn is not None:
            def split(name: str | None) -> None:
                if name and self._edit_phase(
                    target, lambda: self.store.split_phase(target.job_id, target.phase.id, target.turn.turn.turn_id, name,
                                                           expected_revision=target.revision),
                    f"{target.turn.turn.index}번째 차례부터 묶음 '{name}' (으)로 나눴습니다.",
                ):
                    after()

            self.push_screen(NameScreen("새 묶음 이름"), split)
        elif choice == "phase_merge" and target.phase is not None:
            if self._edit_phase(target, lambda: self.store.merge_previous_phase(
                target.job_id, target.phase.id, expected_revision=target.revision,
            ), "앞 묶음과 합쳤습니다."):
                after()
        elif choice == "bundle_rename" and target.phase is not None:
            self.push_screen(NameScreen("묶음 이름 바꾸기", target.phase.name),
                             lambda name: self._rename_phase(target, name))
        elif choice == "bundle_view" and target.phase is not None:
            self._open_bundle_view(target.phase.id)
        elif choice == "bundle_sort" and target.pending is not None:
            count, calls = target.pending.turns, target.pending.calls

            def confirmed(ok: bool | None) -> None:
                if ok:
                    topics.spawn_pending(self.cfg, job_id=target.job_id, max_calls=60)
                    self.notify(f"이 채팅의 미분류 차례 {count}개를 백그라운드에서 정리 중입니다.")

            self.push_screen(ConfirmScreen(
                f"채팅 #{target.job_id}의 미분류 차례 {count}개를 팀장 모델로 정리할까요?\n"
                f"모델 호출 약 {calls}번 (한 번에 최대 60번, 남은 것은 다음에). 요청과 보고가 모델로 전달됩니다."
            ), confirmed)

    def _edit_phase(self, target: _BundleTarget, edit: Callable[[], int], message: str) -> bool:
        """편집 하나를 실행한다. 그사이 바뀌었거나(PhaseConflict) 고칠 수 없거나(PhaseError) 채팅이 지워졌으면 알리기만 한다."""
        try:
            edit()
        except (KeyError, PhaseError) as exc:
            self.notify(f"묶음을 바꾸지 못했습니다: {exc}", severity="warning", timeout=8, markup=False)
            self._bundle_snapshot = None
            self.refresh_jobs()
            return False
        self.notify(message, markup=False)
        self._bundle_snapshot = None
        self.refresh_jobs()
        return True

    def _rename_phase(self, target: _BundleTarget, name: str | None) -> None:
        if not name or target.phase is None or name == target.phase.name:
            return
        self._edit_phase(target, lambda: self.store.rename_phase(
            target.job_id, target.phase.id, name, expected_revision=target.revision,
        ), f"묶음 이름을 '{name}' (으)로 바꿨습니다.")

    def _put_in_group(self, targets: list[int], group_id: int | None) -> None:
        try:
            jobs.set_group(self.store, targets, group_id)
        except JobError as exc:  # 그사이 다른 화면에서 그룹을 지웠다
            self.notify(str(exc), severity="error", timeout=8)
            return
        names = ", ".join(f"#{i}" for i in targets)
        group = next((g.name for g in self.store.list_groups() if g.id == group_id), None)
        # 그룹 이름에 든 대괄호가 markup 으로 해석되지 않게 한다.
        self.notify(f"작업 {names} 을(를) " + (f"그룹 '{group}' 에 넣었습니다." if group_id is not None else "그룹에서 뺐습니다."),
                    markup=False)

    def _new_group(self, targets: list[int], name: str | None, project: str) -> None:
        """project 는 메뉴를 연 때 보던 프로젝트다 (그사이 다른 터미널이 목록을 바꿔 화면이 옮겨져도 대상과 같은 곳에 만든다)."""
        if not name:
            return
        targets = self._targets_left(targets)  # 이름을 쓰는 동안 지워졌을 수 있다: 빈 그룹만 만들지 않는다
        if not targets:
            self.refresh_jobs()
            return
        try:
            group = jobs.create_group(self.store, name, project)
        except JobError as exc:  # 이름이 겹친다
            self.notify(str(exc), severity="warning", timeout=6, markup=False)
            return
        self._put_in_group(targets, group.id)
        self.refresh_jobs()

    def _rename_group(self, group: joblist.JobGroup, name: str | None) -> None:
        if not name or name == group.name:
            return
        try:
            jobs.rename_group(self.store, group.id, name)
        except JobError as exc:
            self.notify(str(exc), severity="warning", timeout=6, markup=False)
            return
        self.notify(f"그룹 이름을 '{name}' (으)로 바꿨습니다.", markup=False)
        self.refresh_jobs()

    def action_remove_job(self) -> None:
        """고른 작업을 삭제한다. Space 로 선택해 둔 작업이 있으면 그것들을 한꺼번에, 없으면 보고 있는 작업 하나를."""
        ids = sorted(self._marked, reverse=True)
        if not ids:
            job = self._selected_job()
            if job is None:
                return
            ids = [job.id]
        names = ", ".join(f"#{i}" for i in ids)

        def remove(targets: list[int], force: bool) -> None:
            done, dirty, errors, messages = [], [], [], []
            for job_id in targets:
                try:
                    messages.append(jobs.remove(self.cfg, self.store, self.store.get_job(job_id), force=force))
                    done.append(job_id)
                except KeyError:
                    messages.append(f"작업 #{job_id} 은(는) 이미 삭제됐습니다.")
                    done.append(job_id)
                except WorktreeRemoveError as exc:
                    (errors if force else dirty).append((job_id, str(exc)))
                except (JobError, gitops.GitError) as exc:
                    errors.append((job_id, str(exc)))
            self._marked -= set(done)
            if messages:
                self.notify("\n".join(messages))
            for job_id, reason in errors:  # 하나가 실패해도 나머지는 지운다. 실패한 것은 이유와 함께 남는다
                self.notify(f"작업 #{job_id}: {reason}", severity="error", timeout=10)
            self.refresh_jobs()  # 목록에서 바로 사라진다
            if dirty:
                left = [job_id for job_id, _ in dirty]
                self.push_screen(
                    ConfirmScreen(
                        f"작업 {', '.join(f'#{i}' for i in left)} 의 worktree 에 검토하지 않은 변경이 있습니다.\n"
                        "변경을 버리고 삭제할까요?"
                    ),
                    lambda ok: remove(left, True) if ok else None,
                )

        question = (
            f"작업 {names} 을(를) 삭제할까요? 목록·기록과 worktree·브랜치가 지워집니다." if len(ids) == 1
            else f"선택한 작업 {len(ids)}개({names})를 삭제할까요? 목록·기록과 worktree·브랜치가 지워집니다."
        )
        self.push_screen(ConfirmScreen(question), lambda ok: remove(ids, False) if ok else None)


# ── 차례 그리기 (전체 보기·타임라인 공용) ───────────────────────────────────
# 내 질문: "나" 머리 + 왼쪽 굵은 막대. AI 가 한 일: "◆ AI" 머리 + 상태 기호·낱말.
# 색 없이도 기호로 구분되게 하고 색은 보조로만 쓴다. 글은 모두 Text 로 만든다 (요청의 대괄호가 markup 이 되지 않게).


def _when(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def _took(seconds: float | None) -> str:
    if seconds is None:
        return ""
    total = int(seconds)
    if total < 60:
        return f"{total}초"
    minutes = total // 60
    return f"{minutes}분" if minutes < 60 else f"{minutes // 60}시간 {minutes % 60}분"


def _plain_report(text: str | None) -> list[str]:
    """보고 Markdown 을 패널에 넣을 평문 줄로 (머리 기호·강조·코드 울타리·링크 주소를 뺀다. 빈 줄은 버린다)."""
    out = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("```") or set(line) <= set("-=|: "):
            continue
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = re.sub(r"^>\s?", "", line)
        line = re.sub(r"^[-*+]\s+", "· ", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        out.append(line.replace("**", "").replace("`", ""))
    return out


def _did_short(view: topics.TurnView) -> str:
    """AI 가 이 차례에 한 일 (한 줄 요약 → 보고 앞부분 → 상태 안내 순)."""
    turn = view.turn
    if turn.state == "running":
        return "일하는 중" + (f" — {view.job.phase}" if view.job.phase else "")
    if turn.state == "queued":
        return "시작을 기다리는 중"
    if view.note is not None and view.note.line:
        return printable(view.note.line)
    report = _plain_report(printable(turn.report))
    if report:
        return " ".join(report)
    return "보고가 남지 않은 옛 차례" if turn.state == "no_report" else "보고가 없습니다"


def _ask_head(turn: Turn, *, bold_chat: bool, tail: str = "") -> Text:
    head = Text()  # 첫 조각에 style 을 주면 뒤에 붙인 글에도 퍼진다: 조각마다 준다
    head.append("나 ", style=f"bold {_ASK_STYLE}")
    head.append(f"#{turn.job_id}", style=f"bold {_ASK_STYLE}" if bold_chat else _ASK_STYLE)
    head.append(f" · {turn.index}번째 요청 · {_when(turn.asked_at)}", style=_ASK_STYLE)
    if tail:
        head.append(f"  {tail}", style="dim")
    return head


def _did_head(view: topics.TurnView) -> Text:
    turn = view.turn
    head = Text()
    head.append("◆ AI ", style=f"bold {_AI_STYLE}")
    head.append(f"{topics.STATE_MARK.get(turn.state, '?')} {topics.STATE_WORD.get(turn.state, turn.state)}",
                style=_STATE_STYLE.get(turn.state, ""))
    facts = []
    if turn.members:
        facts.append("팀원 " + "·".join(turn.members))
    if turn.errors:
        facts.append(f"오류 {turn.errors}")
    if took := _took(turn.seconds):
        facts.append(took)
    if facts:
        head.append(" · " + " · ".join(facts), style="dim")
    return head


def _turn_plain(view: topics.TurnView) -> str:
    """차례 하나를 글자로 (전체 보기 복사). 화면과 같은 머리 기호를 쓴다."""
    turn = view.turn
    lines = [f"▌{_ask_head(turn, bold_chat=True).plain}", *(f"▌{line}" for line in turn.question.splitlines())]
    lines.append(f"    {_did_head(view).plain}")
    if view.note is not None and view.note.line:
        lines.append(f"    {view.note.line}")
    lines += [f"    {line}" for line in (turn.report or _did_short(view)).strip().splitlines()]
    return "\n".join(["", *lines])


def _pbcopy(text: str) -> None:
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=2, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _diff_renderable(text: str) -> Text:
    out = Text()
    for line in text.splitlines():
        if line.startswith(("diff --git", "+++", "---", "index ", "new file", "deleted file")):
            style = "bold"
        elif line.startswith("@@"):
            style = "cyan"
        elif line.startswith("+"):
            style = "green"
        elif line.startswith("-"):
            style = "red"
        else:
            style = ""
        out.append(line + "\n", style=style)
    return out


def timeline_text(store: Store, job: Job) -> str:
    """작업 하나의 타임라인을 화면에 보이는 그대로 글자로 만든다: 위치, 내 질문(▌나), 시각·담당·내용 줄, AI 보고(◆ AI 보고)."""
    lines = [*_ask_lines(job.created_at, job.prompt)[1:], f"위치: {job.workdir}" + (f"  (브랜치 {job.branch})" if job.branch else "")]
    reported = False
    for ev in store.events(job.id):
        question = turns.question_text(ev.message) if ev.kind == FOLLOW_UP else ""
        if ev.kind == RESULT:
            reported = True
            lines += ["", _ai_title(ev.ts), *(f"    {line}" for line in ev.message.strip().splitlines())]
        elif question:
            lines += _ask_lines(ev.ts, question)
        else:
            lines.append(_event_line(ev).plain.rstrip())
    if job.is_terminal:
        lines.append(f"{STATUS_ICON.get(job.status, '?')} {job.status}  {job.phase}"
                     + (f"   비용 ${job.cost_usd:.4f}" if job.cost_usd is not None else ""))
        if job.result and not reported:  # 보고를 이벤트로 남기기 전에 끝난 작업
            lines += ["", _ai_title(None), *(f"    {line}" for line in job.result.strip().splitlines())]
    return "\n".join(lines)


def _ask_lines(ts: float, question: str) -> list[str]:
    head = f"▌나 · {time.strftime('%m-%d %H:%M:%S', time.localtime(ts))}"
    return ["", head, *(f"▌{line}" for line in question.strip().splitlines())]


def _ask_block(ts: float, question: str) -> Static:
    """타임라인의 내 질문: 왼쪽 굵은 막대(CSS border-left) + '나 · 시각' 머리 + 요청 전문."""
    text = Text()
    text.append(f"나 · {time.strftime('%m-%d %H:%M:%S', time.localtime(ts))}", style=f"bold {_ASK_STYLE}")
    text.append("\n" + printable(question).strip())
    return Static(text, classes="ask")


def _ai_title(ts: float | None) -> str:
    """타임라인의 AI 보고 머리. ts 가 없으면 시각 없이 (보고를 이벤트로 남기기 전에 끝난 작업)."""
    return "◆ AI 보고" + (f" ({time.strftime('%H:%M:%S', time.localtime(ts))})" if ts is not None else "")


def _ai_head(ts: float | None) -> Static:
    return Static(Text(_ai_title(ts), style=f"bold {_AI_STYLE}"), classes="ai-head")


def _event_line(ev: EventRow) -> Text:
    ts = time.strftime("%H:%M:%S", time.localtime(ev.ts))
    if ev.kind == QUEUED:
        return Text(f"{ts} ⏳ 대기 (지금 실행이 끝나면 전달): {printable(ev.message)}", style="italic yellow")
    actor_style = "bold magenta" if ev.actor == "팀장" else _ACTOR_COLORS[sum(map(ord, ev.actor)) % len(_ACTOR_COLORS)]
    line = Text(f"{ts} ", style="dim")
    line.append(f"{ev.actor:<10} ", style=actor_style)
    line.append(printable(ev.message), style=_KIND_STYLE.get(ev.kind, ""))
    return line


def run_tui(cfg: Config) -> int:
    store = Store(cfg.db_path)
    try:
        ColidayApp(cfg, store).run()
    finally:
        store.close()
    return 0
