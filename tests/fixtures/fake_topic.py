"""가짜 claude·codex 가 묶기 호출(topics.py)에 돌려줄 답을 만든다.

답은 환경 변수(FAKE_CLAUDE_TOPIC·FAKE_CODEX_TOPIC)로 정한다:
- 없으면 기본 답: 새 묶음 "주문 취소".
- JSON 객체면 그 답. turn_id 가 없으면 질문의 "turn_id=N" 을 채운다 (여러 차례를 물어도 맞는 id 를 돌려준다).
- JSON 배열이면 호출 순서대로 쓰는 답 목록 (n번째 호출에 n번째, 목록보다 많이 부르면 마지막 것). 기록 파일(*_TOPIC_ARGS)의 줄 수로 센다.
- 글자 "fail" 이면 실패(종료 코드 1), 그 밖의 글자는 그대로 답한다 (깨진 JSON 등).
"""
import json
import os
import re

DEFAULT = {"action": "new", "name": "주문 취소", "summary": "주문 취소 API 를 만들었다.", "line": "취소 API 추가"}


def answer(var: str, question: str, record: str | None) -> str | None:
    """돌려줄 답. None 이면 실패로 끝낸다. record 는 이번 호출까지 적힌 기록 파일."""
    raw = os.environ.get(var)
    try:
        item = DEFAULT if raw is None else json.loads(raw)
    except json.JSONDecodeError:
        item = raw
    if isinstance(item, list):
        calls = 0
        if record and os.path.exists(record):
            with open(record) as f:
                calls = max(0, sum(1 for _ in f) - 1)
        item = item[min(calls, len(item) - 1)]
    if item == "fail":
        return None
    if isinstance(item, dict):
        if "turn_id" not in item:
            found = re.search(r"^turn_id=(\d+)", question, re.M)
            item = {"turn_id": int(found.group(1)) if found else 0, **item}
        return json.dumps(item, ensure_ascii=False)
    return str(item)
