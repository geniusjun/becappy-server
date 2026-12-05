"""Startup settings validation must not echo configured values, which may be secrets."""
from pydantic import ValidationError
import pytest

from app.config import Settings


def test_invalid_setting_error_names_the_field_but_not_the_value(monkeypatch):
    canary = "secret-canary-4f2a9c"
    monkeypatch.setenv("HAY_AD_REWARD_AMOUNT", canary)
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)
    message = str(error.value)
    assert "hay_ad_reward_amount" in message
    assert canary not in message


@pytest.mark.parametrize(("name", "value"), [
    ("rate_limit_chat_messages_per_minute", 0), ("rate_limit_training_answers_per_minute", -1),
    ("rate_limit_feedback_per_hour", 0), ("over_limit_crisis_checks_per_day", -1),
    ("over_limit_crisis_check_interval_s", 0), ("jwks_min_refetch_s", 0),
])
def test_limit_settings_reject_out_of_range_values(name, value):
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, **{name: value})
    assert name in str(error.value)
