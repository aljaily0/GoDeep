from app.api import make_plan

def test_local_plan_is_goal_aware_when_ai_is_not_configured(monkeypatch):
    from app import api
    monkeypatch.setattr(api.settings, "openai_api_key", "")
    monkeypatch.setattr(api.settings, "openai_model", "")
    tasks, source = make_plan("إطلاق متجر إلكتروني للمنتجات الرقمية")
    assert source == "local_fallback"
    assert 3 <= len(tasks) <= 10
    assert all(len(t["title"]) >= 2 for t in tasks)
    assert any("متجر إلكتروني" in t["description"] or "متجر إلكتروني" in t["title"] for t in tasks)

def test_priorities_are_valid_in_fallback(monkeypatch):
    from app import api
    monkeypatch.setattr(api.settings, "openai_api_key", "")
    monkeypatch.setattr(api.settings, "openai_model", "")
    tasks, _ = make_plan("تحسين خدمة العملاء")
    assert all(t["priority"] in {"low", "medium", "high", "urgent"} for t in tasks)


def test_local_plan_uses_agent_purpose(monkeypatch):
    from app import api
    monkeypatch.setattr(api.settings, "openai_api_key", "")
    monkeypatch.setattr(api.settings, "openai_model", "")
    tasks, source = make_plan("إطلاق منتج SaaS", "تحليل النمو والتسويق", ["plan.generate"])
    assert source == "local_fallback"
    assert all("تحليل النمو والتسويق" in t["title"] or "تحليل النمو والتسويق" in t["description"] for t in tasks)


def test_ai_ceo_plan_approval_payload_has_bounded_task_list():
    from app.api import PlanApproveIn
    import pytest
    from pydantic import ValidationError

    payload = PlanApproveIn(goal="تحسين عمليات الشركة", request_id="test-request-001", tasks=[{"title": "مراجعة العمليات", "priority": "high"}])
    assert len(payload.tasks) == 1
    with pytest.raises(ValidationError):
        PlanApproveIn(goal="تحسين عمليات الشركة", request_id="test-request-empty", tasks=[])
    with pytest.raises(ValidationError):
        PlanApproveIn(goal="تحسين عمليات الشركة", request_id="test-request-invalid", tasks=[{"title": "x"}])
