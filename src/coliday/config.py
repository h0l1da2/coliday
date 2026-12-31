"""경로와 실행 설정. 모두 환경변수로 덮어쓸 수 있다."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

# Claude 를 띄울 때 첫 요청 컨텍스트를 줄이는 옵션: 플러그인·사용자 MCP 서버, 스킬·슬래시 명령, 안 쓰는 도구를 끈다.
# 서브에이전트(Agent), SendMessage, Bash·Read·Edit·Write, Monitor·TaskStop, ToolSearch 는 그대로 둔다.
# --disallowedTools 는 뒤 인자를 이어 받는 옵션이라 값을 쉼표로 이은 인자 하나로 주고, 뒤에는 늘 다른 옵션이 오게 둔다.
LEAN_CLAUDE_ARGS = [
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--disallowedTools",
    "CronCreate,CronDelete,CronList,DesignSync,EnterWorktree,ExitWorktree,NotebookEdit,PublishPlugin,"
    "PushNotification,RemoteTrigger,ScheduleWakeup,ShareOnboardingGuide,Workflow,McpTaskCheck",
]


@dataclass(frozen=True)
class Config:
    home: Path
    claude_bin: str
    permission_mode: str
    codex_bin: str = "codex"
    max_attempts: int = 5  # 실패한 작업을 처음 포함해 몇 번까지 시도할지 (팀장·팀원 지침에 들어간다)
    open_bin: str = "open"  # 폴더를 파일 탐색기로 여는 명령
    lean_claude: bool = True  # Claude 를 LEAN_CLAUDE_ARGS 로 띄운다 (COLIDAY_CLAUDE_EXTRAS=1 이면 끈다)

    @property
    def db_path(self) -> Path:
        return self.home / "jobs.db"

    @property
    def jobs_dir(self) -> Path:
        return self.home / "jobs"

    @property
    def worktrees_dir(self) -> Path:
        return self.home / "worktrees"

    @property
    def agents_override(self) -> Path:
        return self.home / "agents.json"

    @property
    def team_path(self) -> Path:
        """사용자가 역할별로 바꾼 팀원 구성·프롬프트와 팀장 지시문."""
        return self.home / "team.json"

    @property
    def protected_paths(self) -> list[str]:
        """에이전트가 쓰면 안 되는 파일: 작업 기록 DB (작업별 허용 여부가 들어 있다)."""
        return [f"{self.db_path}{suffix}" for suffix in ("", "-wal", "-shm")]

    @property
    def update_stamp(self) -> Path:
        """새 버전을 마지막으로 확인한 시각 (파일의 수정 시각)."""
        return self.home / "update-check"

    @property
    def models_path(self) -> Path:
        return self.home / "models.json"

    @property
    def projects_path(self) -> Path:
        return self.home / "projects.json"

    def job_dir(self, job_id: int) -> Path:
        return self.jobs_dir / str(job_id)

    def artifacts_dir(self, job_id: int) -> Path:
        """작업이 남기는 스크린샷·영상 등 결과물 폴더."""
        return self.job_dir(job_id) / "artifacts"


def load() -> Config:
    # 심볼릭 링크를 풀어 둔다: Codex 샌드박스는 링크가 낀 경로를 쓰기 폴더로 받지 않는다 (~/.coliday 가 링크일 수 있다).
    home = Path(os.environ.get("COLIDAY_HOME", Path.home() / ".coliday")).expanduser().resolve()
    return Config(
        home=home,
        claude_bin=os.environ.get("COLIDAY_CLAUDE_BIN", "claude"),
        permission_mode=os.environ.get("COLIDAY_PERMISSION_MODE", "auto"),
        codex_bin=os.environ.get("COLIDAY_CODEX_BIN", "codex"),
        max_attempts=_max_attempts(os.environ.get("COLIDAY_MAX_ATTEMPTS")),
        open_bin=os.environ.get("COLIDAY_OPEN_BIN") or ("open" if sys.platform == "darwin" else "xdg-open"),
        # 프로젝트 .mcp.json·스킬·슬래시 명령이 필요한 사용자는 1 로 켜 둔다.
        lean_claude=os.environ.get("COLIDAY_CLAUDE_EXTRAS") != "1",
    )


def _max_attempts(raw: str | None) -> int:
    """COLIDAY_MAX_ATTEMPTS. 비어 있으면 5, 1 이상의 정수가 아니면 오류 (조용히 기본값으로 돌리면 설정이 먹은 줄 안다)."""
    if raw is None or not raw.strip():
        return 5
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise SystemExit(f"COLIDAY_MAX_ATTEMPTS 는 1 이상의 정수여야 합니다: {raw!r}")
    return value
