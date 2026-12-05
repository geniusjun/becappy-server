"""테스트 공통 설정."""
import os

# 설정 기본값은 운영(production)이다. 테스트는 앱을 불러오기 전에 로컬 환경을 명시한다.
os.environ["ENVIRONMENT"] = "local"

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _rate_limits_out_of_the_way(monkeypatch):
    # 요청 수 제한 버킷은 프로세스 안에 남는다. 같은 사용자로 API를 여러 번 부르는 테스트끼리
    # 서로의 횟수를 쓰지 않게 기본은 넉넉히 두고, 제한 테스트만 작은 값으로 바꾼다.
    from app.config import settings
    for name in ("rate_limit_chat_messages_per_minute", "rate_limit_training_answers_per_minute",
                 "rate_limit_feedback_per_hour"):
        monkeypatch.setattr(settings, name, 1_000_000)
