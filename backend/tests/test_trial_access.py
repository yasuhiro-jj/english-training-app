import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")

import app.services.usage_service as usage_module  # noqa: E402
from app.services.usage_service import UsageService  # noqa: E402


def _iso(dt):
    return dt.isoformat()


def _service(props=None, error=False):
    svc = UsageService()

    def query(**_kwargs):
        if error:
            raise RuntimeError("notion down")
        return {"results": [{"properties": props}] if props is not None else []}

    svc.client = SimpleNamespace(databases=SimpleNamespace(query=query))
    return svc


def _props(plan=None, status=None, trial_end=None, created=None):
    props = {}
    if plan:
        props["Subscription Plan"] = {"select": {"name": plan}}
    if status:
        props["Subscription Status"] = {"select": {"name": status}}
    if trial_end:
        props["Trial Ends At"] = {"date": {"start": _iso(trial_end)}}
    if created:
        props["CreatedAt"] = {"date": {"start": _iso(created)}}
    return props


NOW = datetime.now(timezone.utc)


def test_new_user_within_seven_days_has_full_access():
    svc = _service(_props(trial_end=NOW + timedelta(days=6), created=NOW - timedelta(days=1)))
    sub = asyncio.run(svc.get_user_subscription_status("a@example.com"))
    assert sub["status"] == "trial" and sub["is_trial"] is True
    assert asyncio.run(svc.check_access("a@example.com"))["allowed"] is True


def _props_with_usage(trial_end, lessons=0, messages=0, whisper=0.0):
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    props = _props(trial_end=trial_end)
    props["Last Lesson Date"] = {"date": {"start": today.isoformat()}}
    props["Daily Lessons Count"] = {"number": lessons}
    props["Last AI Message Date"] = {"date": {"start": today.isoformat()}}
    props["Daily AI Messages Count"] = {"number": messages}
    props["Whisper Usage Minutes (This Month)"] = {"number": whisper}
    return props


def test_trial_allows_within_limits():
    svc = _service(_props_with_usage(NOW + timedelta(days=3), lessons=0, messages=9, whisper=5.0))
    lesson = asyncio.run(svc.can_use_lesson("a@example.com"))
    assert lesson["allowed"] is True and lesson["remaining_lessons"] == 1
    chat = asyncio.run(svc.can_use_ai_chat("a@example.com"))
    assert chat["allowed"] is True and chat["remaining_messages"] == 1
    whisper = asyncio.run(svc.can_use_whisper("a@example.com", 10))
    assert whisper["allowed"] is True and whisper["remaining_minutes"] == 15.0


def test_trial_daily_limits_are_enforced():
    svc = _service(_props_with_usage(NOW + timedelta(days=3), lessons=1, messages=10))
    lesson = asyncio.run(svc.can_use_lesson("a@example.com"))
    assert lesson["allowed"] is False and "1日1レッスン" in lesson["reason"]
    chat = asyncio.run(svc.can_use_ai_chat("a@example.com"))
    assert chat["allowed"] is False and "1日10メッセージ" in chat["reason"]


def test_trial_whisper_monthly_limit_is_enforced():
    svc = _service(_props_with_usage(NOW + timedelta(days=3), whisper=20.0))
    result = asyncio.run(svc.can_use_whisper("a@example.com", 1))
    assert result["allowed"] is False and result["should_fallback_to_stt"] is True

    svc = _service(_props_with_usage(NOW + timedelta(days=3), whisper=19.0))
    result = asyncio.run(svc.can_use_whisper("a@example.com", 5))
    assert result["allowed"] is False and result["remaining_minutes"] == 1.0


def test_paid_plan_has_no_trial_limits():
    props = _props_with_usage(NOW - timedelta(days=30), lessons=5, messages=50, whisper=100.0)
    props["Subscription Plan"] = {"select": {"name": "Premium"}}
    props["Subscription Status"] = {"select": {"name": "Active"}}
    svc = _service(props)
    assert asyncio.run(svc.can_use_lesson("a@example.com"))["allowed"] is True
    assert asyncio.run(svc.can_use_ai_chat("a@example.com"))["allowed"] is True
    assert asyncio.run(svc.can_use_whisper("a@example.com", 600))["allowed"] is True


def test_unlimited_account_bypasses_trial_limits(monkeypatch):
    monkeypatch.setenv("UNLIMITED_ACCESS_EMAILS", "owner@example.com")
    svc = _service(_props_with_usage(NOW - timedelta(days=90), lessons=9, messages=99, whisper=500.0))
    assert asyncio.run(svc.can_use_lesson("owner@example.com"))["allowed"] is True
    assert asyncio.run(svc.can_use_ai_chat("owner@example.com"))["allowed"] is True
    assert asyncio.run(svc.can_use_whisper("owner@example.com", 600))["allowed"] is True


def test_after_seven_days_all_ai_features_are_blocked():
    svc = _service(_props(trial_end=NOW - timedelta(hours=1)))
    sub = asyncio.run(svc.get_user_subscription_status("a@example.com"))
    assert sub["status"] == "expired" and sub["is_trial"] is False
    for result in (
        asyncio.run(svc.check_access("a@example.com")),
        asyncio.run(svc.can_use_lesson("a@example.com")),
        asyncio.run(svc.can_use_ai_chat("a@example.com")),
        asyncio.run(svc.can_use_whisper("a@example.com", 1)),
    ):
        assert result["allowed"] is False
        assert "プラン" in result["reason"]


def test_naive_notion_date_is_treated_as_utc_without_crashing():
    end = (NOW - timedelta(days=1)).replace(tzinfo=None)
    svc = _service({"Trial Ends At": {"date": {"start": end.isoformat()}}})
    sub = asyncio.run(svc.get_user_subscription_status("a@example.com"))
    assert sub["status"] == "expired"


def test_existing_user_without_end_date_gets_seven_days_from_enforcement_start(monkeypatch):
    props = _props(created=NOW - timedelta(days=200))
    monkeypatch.setattr(usage_module, "TRIAL_ENFORCEMENT_START", NOW - timedelta(days=1))
    assert asyncio.run(_service(props).check_access("a@example.com"))["allowed"] is True

    monkeypatch.setattr(usage_module, "TRIAL_ENFORCEMENT_START", NOW - timedelta(days=8))
    assert asyncio.run(_service(props).check_access("a@example.com"))["allowed"] is False


def test_user_created_after_enforcement_without_end_date_counts_from_created(monkeypatch):
    monkeypatch.setattr(usage_module, "TRIAL_ENFORCEMENT_START", NOW - timedelta(days=30))
    recent = _props(created=NOW - timedelta(days=2))
    old = _props(created=NOW - timedelta(days=10))
    assert asyncio.run(_service(recent).check_access("a@example.com"))["allowed"] is True
    assert asyncio.run(_service(old).check_access("a@example.com"))["allowed"] is False


def test_active_paid_plan_is_allowed_even_after_trial_period():
    for plan in ("Basic", "Premium"):
        svc = _service(_props(plan=plan, status="Active", trial_end=NOW - timedelta(days=30)))
        sub = asyncio.run(svc.get_user_subscription_status("a@example.com"))
        assert sub["status"] == "active" and sub["is_trial"] is False
        assert asyncio.run(svc.check_access("a@example.com"))["allowed"] is True


def test_lapsed_paid_plan_is_blocked():
    for status in ("Expired", "Cancelled", "Canceled"):
        svc = _service(_props(plan="Premium", status=status))
        assert asyncio.run(svc.check_access("a@example.com"))["allowed"] is False


def test_cancelled_subscriber_written_back_as_free_has_no_free_plan():
    # 解約後は「Free / Cancelled」と書き戻される。無料プランはないので、体験期間が過ぎていれば使えない
    svc = _service(_props(plan="Free", status="Cancelled", trial_end=NOW - timedelta(days=60)))
    assert asyncio.run(svc.check_access("a@example.com"))["allowed"] is False


def test_unlimited_account_is_always_allowed(monkeypatch):
    # 体験が終わっていても、契約が切れていても、運営者のアカウントはいつでも使える
    monkeypatch.setenv("UNLIMITED_ACCESS_EMAILS", " Owner@Example.com , other@example.com ")
    expired = _props(plan="Free", status="Cancelled", trial_end=NOW - timedelta(days=90))
    svc = _service(expired)
    assert asyncio.run(svc.check_access("owner@example.com"))["allowed"] is True
    assert asyncio.run(svc.check_access("OTHER@example.com"))["allowed"] is True
    assert asyncio.run(svc.can_use_lesson("owner@example.com"))["allowed"] is True
    sub = asyncio.run(svc.get_user_subscription_status("owner@example.com"))
    assert sub["status"] == "active" and sub["is_trial"] is False
    # 一覧にないアカウントは、通常どおり止まる
    assert asyncio.run(svc.check_access("someone@example.com"))["allowed"] is False


def test_unlimited_accounts_unset_means_nobody_is_exempt(monkeypatch):
    monkeypatch.delenv("UNLIMITED_ACCESS_EMAILS", raising=False)
    svc = _service(_props(trial_end=NOW - timedelta(days=1)))
    assert asyncio.run(svc.check_access("owner@example.com"))["allowed"] is False


def test_notion_error_does_not_lock_users_out():
    svc = _service(error=True)
    assert asyncio.run(svc.check_access("a@example.com"))["allowed"] is True
