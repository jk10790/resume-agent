from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from api.main import app
from resume_agent.services.discover_roles_service import DiscoverConfigError
from resume_agent.services.resume_source import ResumeUnavailable


def _mock_local_user(_request):
    return {"id": 1, "email": "tester@example.com"}


def test_discover_status_endpoint(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr(
        "api.routers.discover._service",
        lambda: Mock(get_status=Mock(return_value={"enabled": False, "configured": False, "provider": "none", "reason": "missing"})),
    )

    response = client.get("/api/discover/status")

    assert response.status_code == 200
    assert response.json()["configured"] is False


def test_discover_open_in_tailor_endpoint(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    monkeypatch.setattr(
        "api.routers.discover._service",
        lambda: Mock(
            open_in_tailor=Mock(
                return_value={
                    "discover_seed": {
                        "discovered_role_id": 12,
                        "company": "Acme",
                        "job_title": "Applied AI Engineer",
                        "job_url": "https://example.com/job",
                        "jd_text": "Role details",
                    }
                }
            )
        ),
    )

    response = client.post("/api/discover/roles/12/open-in-tailor", json={})

    assert response.status_code == 200
    assert response.json()["discover_seed"]["discovered_role_id"] == 12


def test_discover_saved_searches_endpoint(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    monkeypatch.setattr(
        "api.routers.discover._service",
        lambda: Mock(
            list_saved_searches=Mock(return_value=[{"id": 1, "name": "Remote AI", "criteria": {"search_intent": "ai"}}]),
            save_search=Mock(return_value={"id": 1, "name": "Remote AI", "criteria": {"search_intent": "ai"}}),
        ),
    )

    list_response = client.get("/api/discover/saved-searches")
    create_response = client.post(
        "/api/discover/saved-searches",
        json={"name": "Remote AI", "criteria": {"search_intent": "ai"}, "is_default": False},
    )

    assert list_response.status_code == 200
    assert list_response.json()["saved_searches"][0]["name"] == "Remote AI"
    assert create_response.status_code == 200
    assert create_response.json()["id"] == 1


def test_discover_analytics_endpoint(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    monkeypatch.setattr(
        "api.routers.discover._service",
        lambda: Mock(
            get_analytics=Mock(
                return_value={
                    "feedback_total": 17,
                    "restore_rate_percent": 12.5,
                    "funnel": {"discovered_roles": 30, "shortlisted_roles": 8},
                }
            )
        ),
    )

    response = client.get("/api/discover/analytics")

    assert response.status_code == 200
    assert response.json()["feedback_total"] == 17


def test_discover_search_returns_503_when_not_configured(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    service = Mock()
    service.search_roles.side_effect = DiscoverConfigError("missing provider")
    monkeypatch.setattr("api.routers.discover._service", lambda: service)

    response = client.post("/api/discover/search", json={"search_intent": "backend"})

    assert response.status_code == 503
    assert response.json()["detail"] == "missing provider"


def test_tailor_resume_request_disables_application_tracking_for_discovery(monkeypatch):
    """A role reached from Discovery is tracked by Discovery, not twice."""
    client = TestClient(app)
    monkeypatch.setattr("api.main.get_local_user_from_request", _mock_local_user)
    monkeypatch.setattr("api.main.get_google_services_from_request", lambda _request: None)

    captured = {}
    orchestrator = Mock()
    orchestrator.evaluate_fit.return_value = SimpleNamespace(
        evaluation=SimpleNamespace(
            score=7,
            should_apply=True,
            confidence=0.8,
            matching_areas=[],
            missing_areas=[],
            recommendations=[],
            reasoning="",
        ),
        usage={},
        steps=[],
    )

    def tailor(tailor_request, **kwargs):
        captured["track_application"] = tailor_request.track_application
        captured["discovered_role_id"] = tailor_request.discovered_role_id
        return SimpleNamespace(
            tailored_resume="DRAFT",
            evaluation=None,
            strategy_brief=None,
            strategy_brief_id=None,
            validation=None,
            review_bundle=None,
            ats_score=None,
            original_resume_text="ORIGINAL",
            doc_url=None,
            diff_path=None,
            application_id=None,
            usage={},
            steps=[],
        )

    orchestrator.tailor.side_effect = tailor
    monkeypatch.setattr("api.main.ResumeOrchestrator", lambda *args, **kwargs: orchestrator)

    response = client.post(
        "/api/tailor-resume",
        json={
            "company": "Acme",
            "job_title": "Applied AI Engineer",
            "jd_text": "Role details",
            "track_application": True,
            "discovered_role_id": 99,
        },
    )

    assert response.status_code == 200
    # Drain the SSE stream so the background pipeline actually runs.
    assert "approval_required" in response.text
    assert captured == {"track_application": False, "discovered_role_id": 99}


def test_discover_evaluate_fit_endpoint(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    monkeypatch.setattr("api.routers.discover.get_google_services_from_request", lambda _request: ("drive", "docs"))
    evaluate = Mock(
        return_value={
            "role": {"id": 12, "fit_score": 8, "fit_should_apply": True},
            "evaluation": {"score": 8, "should_apply": True, "confidence": "high"},
        }
    )
    monkeypatch.setattr("api.routers.discover._service", lambda: Mock(evaluate_role_fit=evaluate))

    response = client.post("/api/discover/roles/12/evaluate-fit", json={"resume_doc_id": "doc-1"})

    assert response.status_code == 200
    assert response.json()["evaluation"]["score"] == 8
    assert response.json()["role"]["fit_score"] == 8
    assert evaluate.call_args.kwargs["resume_doc_id"] == "doc-1"


def test_discover_evaluate_fit_endpoint_returns_404_for_unknown_role(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    monkeypatch.setattr("api.routers.discover.get_google_services_from_request", lambda _request: None)
    monkeypatch.setattr(
        "api.routers.discover._service",
        lambda: Mock(evaluate_role_fit=Mock(side_effect=KeyError("Role not found"))),
    )

    response = client.post("/api/discover/roles/999/evaluate-fit", json={})

    assert response.status_code == 404


@pytest.mark.parametrize(
    "code,expected_status",
    [
        ("no_google_session", 401),
        ("no_resume_configured", 400),
        ("resume_forbidden", 403),
        ("no_jd_text", 400),
        ("failed", 500),
    ],
)
def test_discover_evaluate_fit_endpoint_maps_error_codes(monkeypatch, code, expected_status):
    client = TestClient(app, raise_server_exceptions=False)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    monkeypatch.setattr("api.routers.discover.get_google_services_from_request", lambda _request: None)
    monkeypatch.setattr(
        "api.routers.discover._service",
        lambda: Mock(evaluate_role_fit=Mock(side_effect=ResumeUnavailable("nope", code=code))),
    )

    response = client.post("/api/discover/roles/12/evaluate-fit", json={})

    assert response.status_code == expected_status


def test_discover_roles_endpoint_passes_sort_and_filter(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    list_roles = Mock(return_value=[{"id": 1, "company": "Acme", "fit_score": 8}])
    monkeypatch.setattr("api.routers.discover._service", lambda: Mock(list_roles=list_roles))

    response = client.get("/api/discover/roles?sort=fit&evaluated_only=true")

    assert response.status_code == 200
    assert response.json()["roles"][0]["fit_score"] == 8
    assert list_roles.call_args.kwargs["sort"] == "fit"
    assert list_roles.call_args.kwargs["evaluated_only"] is True


def test_discover_roles_endpoint_rejects_unknown_sort(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    monkeypatch.setattr(
        "api.routers.discover._service",
        lambda: Mock(list_roles=Mock(side_effect=ValueError("Unsupported sort"))),
    )

    response = client.get("/api/discover/roles?sort=nonsense")

    assert response.status_code == 400


# ---------------------------------------------------------------------------
# WP7 deep-link resolution: GET /roles/{role_id} (existing endpoint, reused
# for `/discover/role/{id}`) and the new GET /tailor-runs/{run_id} (for
# `/tailor/run/{run_id}`).
# ---------------------------------------------------------------------------


def test_discover_get_role_detail_endpoint_returns_role(monkeypatch):
    """The happy path for a `/discover/role/{id}` deep link."""
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    get_role_detail = Mock(return_value={"id": 42, "company": "Acme", "job_title": "Staff Engineer"})
    monkeypatch.setattr("api.routers.discover._service", lambda: Mock(get_role_detail=get_role_detail))

    response = client.get("/api/discover/roles/42")

    assert response.status_code == 200
    assert response.json()["id"] == 42
    # Not just "got a 200" -- confirm the router actually delegated to the
    # user-scoped lookup with *this* session's user id and the requested role.
    get_role_detail.assert_called_once_with(1, 42)


def test_discover_get_role_detail_endpoint_404s_for_unknown_role(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    get_role_detail = Mock(return_value=None)
    monkeypatch.setattr("api.routers.discover._service", lambda: Mock(get_role_detail=get_role_detail))

    response = client.get("/api/discover/roles/999")

    assert response.status_code == 404
    get_role_detail.assert_called_once_with(1, 999)


def test_discover_get_role_detail_endpoint_404s_for_role_owned_by_another_user(monkeypatch):
    """`get_role_detail` is user-scoped inside the service (it reads
    `discovered_roles WHERE user_id = ?`), so a role that exists but belongs
    to someone else comes back as None exactly like an unknown id -- the
    router has no separate ownership check to bypass. Asserting the call args
    (not just the status code) is the point: a router that always 404'd
    regardless of what the service returned would also pass a bare status
    check here.
    """
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    get_role_detail = Mock(return_value=None)
    monkeypatch.setattr("api.routers.discover._service", lambda: Mock(get_role_detail=get_role_detail))

    response = client.get("/api/discover/roles/77")

    assert response.status_code == 404
    assert response.json()["detail"]
    get_role_detail.assert_called_once_with(1, 77)


def _make_pipeline_run(**overrides):
    """Insert a real `pipeline_runs` row via the actual storage functions.

    Used instead of mocking `get_run`/`get_pipeline_run` so these tests prove
    the endpoint's user-scoping against a real row, not against a mock primed
    to answer however the test wants.
    """
    import uuid as _uuid

    from resume_agent.storage import user_store

    run_id = overrides.pop("run_id", None) or str(_uuid.uuid4())
    defaults = dict(
        pipeline="tailor_resume",
        user_id=1,
        context={"request": {}},
        completed_steps=["load_profile", "load_resume"],
        tape=[],
        pending_task={"task_id": "fit.evaluate", "prepare_token": "tok-1"},
        status="awaiting_completion",
    )
    defaults.update(overrides)
    user_store.create_pipeline_run(run_id, defaults.pop("pipeline"), **defaults)
    return run_id


def test_discover_tailor_run_endpoint_returns_status_and_current_step(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    run_id = _make_pipeline_run(
        completed_steps=["load_profile", "load_resume"],
        status="awaiting_completion",
        pending_task={"task_id": "fit.evaluate", "prepare_token": "tok-1"},
    )

    response = client.get(f"/api/discover/tailor-runs/{run_id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["run_id"] == run_id
    assert payload["pipeline"] == "tailor_resume"
    assert payload["status"] == "awaiting_completion"
    assert payload["awaiting_completion"] is True
    # "understand_inputs" is the first tailor_resume step not yet completed --
    # proves the endpoint actually walked the real pipeline definition rather
    # than echoing something static.
    assert payload["current_step"] == "understand_inputs"
    assert payload["pending_task_id"] == "fit.evaluate"


def test_discover_tailor_run_endpoint_reports_completed_run(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    all_steps = [
        "load_profile",
        "load_resume",
        "understand_inputs",
        "evaluate_fit",
        "build_strategy",
        "tailor_resume",
        "humanize",
        "score_ats",
        "validate",
        "enforce_grounding",
        "build_review",
    ]
    run_id = _make_pipeline_run(completed_steps=all_steps, status="completed", pending_task=None)

    response = client.get(f"/api/discover/tailor-runs/{run_id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "completed"
    assert payload["awaiting_completion"] is False
    assert payload["current_step"] is None
    assert payload["pending_task_id"] is None


def test_discover_tailor_run_endpoint_404s_for_unknown_run(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)

    response = client.get("/api/discover/tailor-runs/does-not-exist")

    assert response.status_code == 404


def test_discover_tailor_run_endpoint_404s_for_run_owned_by_another_user(monkeypatch):
    """A run started under a different user id must not resolve for user 1 --
    treated as not found, not as a 403, matching the role endpoint's
    convention above.
    """
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    run_id = _make_pipeline_run(user_id=2)

    response = client.get(f"/api/discover/tailor-runs/{run_id}")

    assert response.status_code == 404


def test_discover_tailor_run_endpoint_404s_for_run_with_no_owner(monkeypatch):
    """A run with `user_id IS NULL` (nullable column) belongs to nobody and
    must not be treated as publicly readable.
    """
    client = TestClient(app)
    monkeypatch.setattr("api.routers.discover.get_local_user", _mock_local_user)
    run_id = _make_pipeline_run(user_id=None)

    response = client.get(f"/api/discover/tailor-runs/{run_id}")

    assert response.status_code == 404
