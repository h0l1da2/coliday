"""에이전트 글의 터미널 제어 문자 거르기."""

from coliday.safetext import ESC_MARK, printable


def test_줄바꿈과_탭은_남기고_ESC_는_보이는_기호로_나머지_제어_문자는_지운다():
    assert printable(None) == "" and printable("") == ""
    assert printable("가\n나\t다") == "가\n나\t다"
    assert printable("a\r\nb\rc") == "a\nb\nc"
    assert printable("x\x1b[2Jy") == f"x{ESC_MARK}[2Jy"
    assert printable("\x1b]52;c;aGVsbG8=\x07") == f"{ESC_MARK}]52;c;aGVsbG8="       # OSC 52 클립보드 쓰기
    assert printable("a\x9b31mb\x85c") == "a31mbc"                               # C1 (8비트 CSI, NEL)
    assert printable("a\x00\x08\x7fb") == "ab"                                   # C0·DEL
    bidi = "".join(chr(c) for c in [*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F, 0x061C])
    assert printable(f"관리자{bidi}는") == "관리자는"
    assert printable("한글 [bold]그대로[/bold] ✓ 😀") == "한글 [bold]그대로[/bold] ✓ 😀"


NASTY = "이름\x1b[2J\x1b]52;c;aGVsbG8=\x07\x9b31m‮끝"


def test_묶음_이름_요약은_저장할_때와_그릴_때_제어_문자를_거른다():
    from types import SimpleNamespace

    from coliday import store as store_mod, topics
    from coliday.tui import ColidayApp, _did_short

    for text in (topics._clean(NASTY, 200), store_mod._phase_text(NASTY, 200, "묶음 이름")):
        assert "\x1b" not in text and "\x9b" not in text and "‮" not in text and "\x07" not in text
        assert text.startswith("이름") and text.endswith("끝")
    # 옛 DB 에 이미 저장된 글도 그릴 때 거른다
    item = SimpleNamespace(phase=SimpleNamespace(position=1, name=NASTY), turn_count=2)
    row = ColidayApp._phase_row(item, 200).plain
    assert "\x1b" not in row and "‮" not in row and "␛" in row
    view = SimpleNamespace(turn=SimpleNamespace(state="done", report=None), note=SimpleNamespace(line=NASTY), job=None)
    assert "\x1b" not in _did_short(view)
