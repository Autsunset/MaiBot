"""人物画像的备用模型调度，不保存人物、会话或请求内容。"""

from functools import lru_cache
from threading import Lock
from time import monotonic
from typing import Dict, Iterable, Tuple


class ProfileRetryHistory:
    """在同一配置版本内共享短期记录，首选模型始终按配置尝试。"""

    _WINDOW_SECONDS = 15 * 60

    def __init__(self, revision: int) -> None:
        self.revision = revision
        self._lock = Lock()
        self._outcomes: Dict[str, Tuple[float, int]] = {}

    def record(self, name: str, *, timed_out: bool) -> None:
        with self._lock:
            now = monotonic()
            previous = self._outcomes.get(name)
            streak = 0
            if timed_out:
                streak = 1
                if previous and now - previous[0] < self._WINDOW_SECONDS:
                    streak += previous[1]
            self._outcomes[name] = (now, streak)

    def forget(self, name: str) -> None:
        with self._lock:
            self._outcomes.pop(name, None)

    def choose(self, available: Iterable[str]) -> str:
        """只有连续超时的候选排在近期成功者之前时才调整顺序，不删除任何候选。"""
        with self._lock:
            cutoff = monotonic() - self._WINDOW_SECONDS
            names = iter(available)
            first = next(names)
            outcome = self._outcomes.get(first)
            if outcome is None or outcome[0] <= cutoff or outcome[1] < 2:
                return first
            for name in names:
                outcome = self._outcomes.get(name)
                if outcome is None or outcome[0] <= cutoff or outcome[1] == 1:
                    break
                if outcome[1] == 0:
                    return name
            return first


@lru_cache(maxsize=1)
def profile_retry_history(revision: int) -> ProfileRetryHistory:
    return ProfileRetryHistory(revision)
