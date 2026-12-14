from app.models import SoftwareProject, SoftwareTask
from app.api import SoftwareProjectIn, SoftwareTaskIn, SoftwareTaskPatch


def test_software_project_input_validation():
    project = SoftwareProjectIn(name="Internal CRM", objective="Track development", requirements=["login", "audit log"])
    assert project.name == "Internal CRM"
    assert len(project.requirements) == 2


def test_software_task_roles_and_statuses_are_constrained():
    task = SoftwareTaskIn(title="Create API", role="backend")
    assert task.role == "backend"
    assert SoftwareTaskPatch(status="in_progress").status == "in_progress"


def test_software_factory_models_are_company_scoped():
    assert SoftwareProject.__tablename__ == "software_projects"
    assert SoftwareTask.__tablename__ == "software_tasks"
    assert "company_id" in SoftwareProject.__table__.columns
    assert "company_id" in SoftwareTask.__table__.columns


def test_software_task_priority_is_constrained():
    task = SoftwareTaskIn(title="Review security", role="devsecops", priority="critical")
    assert task.priority == "critical"
    assert "priority" in SoftwareTask.__table__.columns
    assert "dependencies_json" in SoftwareTask.__table__.columns
