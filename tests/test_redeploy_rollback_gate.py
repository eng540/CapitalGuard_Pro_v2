"""Official rollback: the procedure owns the switch, by pinned identity,
and one destination identity proven against the target service itself
binds the compatibility check, the readiness reads, and the deploy.

The operator names only the target release SHA and the Railway
destination identity (project/environment/service) -- no public URL, no
database URL, no free redeploy command. The destination's database and
readiness point are resolved from that service's own provider answers;
a database/readiness point of another service, an unverifiable
destination, or drift before the switch is a declared refusal with
zero switching. Tests fake only the provider boundary (the Railway
CLI adapter); all identifiers are synthetic.
"""
import os
import subprocess
from pathlib import Path

import pytest

from capitalguard.application.services import rollback_redeploy as rr

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "redeploy_previous_release.sh"
CURRENT = "c" * 40
OTHER = "b" * 40
DEST = dict(project_id="synthetic-project", environment="production",
            service="synthetic-service")
SYNTHETIC_DB = "postgresql://synthetic:synthetic@synthetic-db.invalid:5432/synthetic"
SYNTHETIC_PUBLIC = "https://synthetic-service.up.railway.app"


def _destination(**overrides):
    fields = dict(**DEST, database_url=SYNTHETIC_DB,
                  public_url=SYNTHETIC_PUBLIC)
    fields.update(overrides)
    return rr.RollbackDestination(**fields)


OLD_DEPLOYMENT = ("synthetic-deployment-old", "SUCCESS")
NEW_DEPLOYMENT = ("synthetic-deployment-new", "SUCCESS")


class FakeAdapter:
    """Fake at the official-mechanism boundary only."""

    def __init__(self, active_sequence, destinations=None,
                 deployments_sequence=None,
                 deploy_return="synthetic-deployment-new"):
        self.active_sequence = list(active_sequence)
        self.destinations = list(destinations or [_destination()])
        # Default: one old deployment before the switch, exactly one
        # new SUCCESS deployment after it.
        self.deployments_sequence = list(
            deployments_sequence
            or [[OLD_DEPLOYMENT], [NEW_DEPLOYMENT, OLD_DEPLOYMENT]])
        self.resolutions = []
        self.readiness_urls = []
        self.deploys = []
        self.deployment_calls = []
        self.deploy_return = deploy_return

    def deployments(self, destination):
        self.deployment_calls.append(destination)
        if len(self.deployments_sequence) > 1:
            return self.deployments_sequence.pop(0)
        return self.deployments_sequence[0]

    def resolve_destination(self, project_id, environment, service):
        self.resolutions.append((project_id, environment, service))
        if len(self.destinations) > 1:
            return self.destinations.pop(0)
        return self.destinations[0]

    def deploy(self, worktree, pinned_sha, destination):
        head = subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.deploys.append({"worktree_head": head, "pinned": pinned_sha,
                             "destination": destination})
        # The switch call returns the deployment id IT created.
        return self.deploy_return

    def active_build_commit(self, public_url):
        self.readiness_urls.append(public_url)
        if len(self.active_sequence) > 1:
            return self.active_sequence.pop(0)
        return self.active_sequence[0]


@pytest.fixture()
def release_repo(tmp_path):
    """Synthetic release repo: two commits, alembic head in the first."""
    repo = tmp_path / "repo"
    (repo / "alembic" / "versions").mkdir(parents=True)
    (repo / "alembic" / "versions" / "a.py").write_text(
        "revision = '20260101_base'\ndown_revision = None\n")
    (repo / "alembic" / "versions" / "b.py").write_text(
        "revision = '20260102_next'\ndown_revision = '20260101_base'\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True, env=env).stdout.strip()

    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    git("add", "-A")
    git("commit", "-qm", "synthetic release")
    target = git("rev-parse", "HEAD")
    (repo / "later.txt").write_text("later\n")
    git("add", "-A")
    git("commit", "-qm", "later release")
    return repo, target, git("rev-parse", "HEAD")


def _run(repo, target, adapter, check=lambda head, db: True):
    return rr.rollback_redeploy(
        target, repo=str(repo), adapter=adapter, compatibility_check=check,
        verify_timeout=0, verify_interval=0, sleep=lambda s: None,
        log=lambda *a: None, **DEST)


def test_match_switches_exactly_once_with_full_checked_identity(release_repo):
    repo, target, _later = release_repo
    adapter = FakeAdapter([CURRENT, target])
    checked = []
    pinned = _run(repo, target[:12], adapter,
                  check=lambda head, db: checked.append((head, db)) or True)
    assert pinned == target  # short name pinned once to the full identity
    # The checked database is the destination service's own, and the
    # readiness reads and the one deploy all derive from that same
    # resolved destination object.
    assert checked == [("20260102_next", SYNTHETIC_DB)]
    assert adapter.readiness_urls == [SYNTHETIC_PUBLIC, SYNTHETIC_PUBLIC]
    assert len(adapter.deploys) == 1
    deploy = adapter.deploys[0]
    assert deploy["pinned"] == target
    assert deploy["worktree_head"] == target  # switched checkout == checked identity
    assert deploy["destination"] == _destination()
    assert adapter.resolutions == [("synthetic-project", "production",
                                    "synthetic-service")] * 2  # before check + before switch
    # Deployment ids snapshotted before the switch and re-read after:
    # success is bound to the id the switch call itself returned,
    # verified in the same destination -- not the SHA alone, and not
    # a new deployment merely appearing in the list.
    assert adapter.deployment_calls == [_destination(), _destination()]


def test_compatibility_refusal_zero_switching(release_repo):
    repo, target, _later = release_repo
    adapter = FakeAdapter([CURRENT, target])
    with pytest.raises(rr.DeclaredRefusal):
        _run(repo, target, adapter, check=lambda head, db: False)
    assert adapter.deploys == []


def test_unknown_or_malformed_identity_zero_switching(release_repo):
    repo, _target, _later = release_repo
    for bad in ("not-a-sha", "d" * 40, "", None):
        adapter = FakeAdapter([CURRENT])
        with pytest.raises(rr.DeclaredRefusal):
            _run(repo, bad, adapter)
        assert adapter.deploys == []


def test_unknown_active_identity_zero_switching(release_repo):
    repo, target, _later = release_repo
    adapter = FakeAdapter([None])
    with pytest.raises(rr.DeclaredRefusal):
        _run(repo, target, adapter)
    assert adapter.deploys == []


def test_checkout_identity_mismatch_zero_switching(release_repo, monkeypatch):
    """If the tree ready to switch is not the pinned identity, refuse
    before the provider is ever called."""
    repo, target, later = release_repo
    real_git = rr._git

    def wrong_checkout(repo_arg, *args):
        if args[:2] == ("worktree", "add"):
            args = (*args[:-1], later)  # materialize a different release
        return real_git(repo_arg, *args)

    monkeypatch.setattr(rr, "_git", wrong_checkout)
    adapter = FakeAdapter([CURRENT, target])
    with pytest.raises(rr.DeclaredRefusal):
        _run(repo, target, adapter)
    assert adapter.deploys == []


def test_post_switch_identity_mismatch_is_declared_failure(release_repo):
    repo, target, _later = release_repo
    adapter = FakeAdapter([CURRENT, OTHER])  # active never becomes target
    with pytest.raises(rr.SwitchUnproven):
        _run(repo, target, adapter)
    assert len(adapter.deploys) == 1  # attempted once, never claimed proven
    assert adapter.deploys[0]["pinned"] == target


def test_already_active_target_reports_no_switch(release_repo):
    """Target already serving: «الهدف مفعّل بالفعل», zero deploys --
    a no-op is never announced as a switch."""
    repo, target, _later = release_repo
    adapter = FakeAdapter([target])
    logs, checked = [], []
    pinned = rr.rollback_redeploy(
        target, repo=str(repo), adapter=adapter,
        compatibility_check=lambda head, db: checked.append(head) or True,
        verify_timeout=0, verify_interval=0, sleep=lambda s: None,
        log=logs.append, **DEST)
    assert pinned == target
    assert adapter.deploys == []
    assert checked == []  # nothing to switch, nothing checked for switching
    assert any("الهدف مفعّل بالفعل" in line for line in logs)
    assert not any("التبديل مثبت" in line for line in logs)


def test_matching_sha_without_new_deployment_is_not_a_switch(release_repo):
    """The earlier isolated case, still binding: /ready reports the
    target SHA after the request, but the deployment id this call
    returned never appears in the destination -- no activation by
    this procedure is proven, so success must not be announced."""
    repo, target, _later = release_repo
    adapter = FakeAdapter([CURRENT, target],
                          deployments_sequence=[[OLD_DEPLOYMENT]])
    with pytest.raises(rr.SwitchUnproven):
        _run(repo, target, adapter)
    assert len(adapter.deploys) == 1  # attempted once, never claimed proven


def test_new_deployment_failed_is_not_a_switch(release_repo):
    repo, target, _later = release_repo
    adapter = FakeAdapter(
        [CURRENT, target],
        deployments_sequence=[[OLD_DEPLOYMENT],
                              [("synthetic-deployment-new", "FAILED"),
                               OLD_DEPLOYMENT]])
    with pytest.raises(rr.SwitchUnproven):
        _run(repo, target, adapter)
    assert len(adapter.deploys) == 1


def test_other_new_deployment_success_does_not_prove_this_request(release_repo):
    """The reviewer's case: a new SUCCESS deployment appears in the
    list and /ready matches, but it is not the id this switch call
    returned -- appearance proves nothing about whose request it was."""
    repo, target, _later = release_repo
    adapter = FakeAdapter(
        [CURRENT, target],
        deployments_sequence=[[OLD_DEPLOYMENT],
                              [("synthetic-deployment-other", "SUCCESS"),
                               OLD_DEPLOYMENT]])
    with pytest.raises(rr.SwitchUnproven):
        _run(repo, target, adapter)
    assert len(adapter.deploys) == 1


def test_concurrent_other_deployment_does_not_block_returned_id(release_repo):
    """A concurrent deployment is irrelevant once the id returned by
    this call itself is SUCCESS in the destination and /ready matches:
    the binding is the returned id, not list exclusivity."""
    repo, target, _later = release_repo
    adapter = FakeAdapter(
        [CURRENT, target],
        deployments_sequence=[[OLD_DEPLOYMENT],
                              [NEW_DEPLOYMENT,
                               ("synthetic-deployment-other", "SUCCESS"),
                               OLD_DEPLOYMENT]])
    assert _run(repo, target, adapter) == target
    assert len(adapter.deploys) == 1


def test_returned_id_failed_while_other_succeeds_is_not_a_switch(release_repo):
    repo, target, _later = release_repo
    adapter = FakeAdapter(
        [CURRENT, target],
        deployments_sequence=[[OLD_DEPLOYMENT],
                              [("synthetic-deployment-new", "FAILED"),
                               ("synthetic-deployment-other", "SUCCESS"),
                               OLD_DEPLOYMENT]])
    with pytest.raises(rr.SwitchUnproven):
        _run(repo, target, adapter)
    assert len(adapter.deploys) == 1


def test_switch_call_returning_no_or_stale_id_is_not_a_switch(release_repo):
    """No returned id, or a returned id that already existed before
    the request, can never prove this request activated anything --
    even with a matching SHA and a new SUCCESS deployment listed."""
    repo, target, _later = release_repo
    for returned in (None, "", OLD_DEPLOYMENT[0]):
        adapter = FakeAdapter([CURRENT, target], deploy_return=returned)
        with pytest.raises(rr.SwitchUnproven):
            _run(repo, target, adapter)
        assert len(adapter.deploys) == 1


def test_up_detach_json_result_deployment_id_parsing(monkeypatch):
    """The real adapter switches with `railway up --detach --json`
    together -- never `--json` alone, whose attached result is a bare
    status object carrying no deployment id -- and reads the id from
    that call's own result object, never from log lines. A call that
    succeeds but returns no/conflicting id is submitted-but-unproven
    (the deployment may already have been submitted; never
    automatically resubmitted, exactly one submit call), and a
    failing call is unproven."""
    import json as _json

    calls = []

    def fake_up(stdout, returncode=0):
        def run(argv, **kwargs):
            calls.append(list(argv))
            # --detach AND --json together, in that contract order:
            assert argv[:4] == ["railway", "up", "--detach", "--json"]
            return subprocess.CompletedProcess(
                argv, returncode, stdout=stdout, stderr="")
        return run

    adapter = rr.RailwayCliAdapter()
    ndjson = "\n".join([
        _json.dumps({"level": "info", "message": "building",
                     "deploymentId": "synthetic-log-line-id"}),
        _json.dumps({"deploymentId": "synthetic-deployment-new",
                     "status": "SUCCESS"}),
    ])
    monkeypatch.setattr(rr.subprocess, "run", fake_up(ndjson))
    assert adapter.deploy(Path("."), "a" * 40,
                          _destination()) == "synthetic-deployment-new"
    assert len(calls) == 1
    # The reviewer's case: the ordinary attached success result
    # carries no deployment id. Submitted-but-unproven, reported as
    # possibly already submitted, exactly one submit call, no resend.
    for bad in (_json.dumps({"status": "success"}),
                _json.dumps({"deploymentId": "synthetic-one",
                             "deployment": {"id": "synthetic-two"}}),
                "not json at all", ""):
        calls.clear()
        monkeypatch.setattr(rr.subprocess, "run", fake_up(bad))
        with pytest.raises(rr.SwitchSubmittedUnproven) as excinfo:
            adapter.deploy(Path("."), "a" * 40, _destination())
        assert "قد يكون النشر أُرسل" in str(excinfo.value)
        assert "لا إعادة إرسال تلقائية" in str(excinfo.value)
        assert len(calls) == 1  # never automatically resubmitted
    calls.clear()
    monkeypatch.setattr(rr.subprocess, "run", fake_up(ndjson, returncode=1))
    with pytest.raises(rr.SwitchUnproven):
        adapter.deploy(Path("."), "a" * 40, _destination())
    assert len(calls) == 1


def test_submit_timeout_is_submitted_unproven_never_resubmitted(monkeypatch):
    """A timeout after the submit call has begun loses the response,
    which does not prove the request never arrived: it is
    submitted-but-unproven (exit 3 through SwitchUnproven), reported
    as possibly already submitted with no automatic resend, and the
    submit is attempted exactly once."""
    calls = []

    def timing_out(argv, **kwargs):
        calls.append(list(argv))
        assert argv[:4] == ["railway", "up", "--detach", "--json"]
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(rr.subprocess, "run", timing_out)
    adapter = rr.RailwayCliAdapter()
    with pytest.raises(rr.SwitchSubmittedUnproven) as excinfo:
        adapter.deploy(Path("."), "a" * 40, _destination())
    assert isinstance(excinfo.value, rr.SwitchUnproven)  # exit 3
    assert "قد يكون النشر أُرسل" in str(excinfo.value)
    assert "لا إعادة إرسال تلقائية" in str(excinfo.value)
    assert len(calls) == 1  # never automatically resubmitted


def test_submitted_without_id_through_procedure_never_resubmits(release_repo):
    """Through the whole procedure: a switch call returning no id is
    submitted-but-unproven with the explicit possibly-submitted /
    no-automatic-resend report, and exactly one deploy is attempted."""
    repo, target, _later = release_repo
    adapter = FakeAdapter([CURRENT, target], deploy_return=None)
    with pytest.raises(rr.SwitchSubmittedUnproven) as excinfo:
        _run(repo, target, adapter)
    assert "قد يكون النشر أُرسل" in str(excinfo.value)
    assert "لا إعادة إرسال تلقائية" in str(excinfo.value)
    assert len(adapter.deploys) == 1


def test_result_parser_exception_is_logged_not_swallowed(monkeypatch, caplog):
    """Governance: an unreadable line in the detach result stream is
    logged with context, never silently swallowed -- and the refusal
    still stands when no id is proven (no weakening)."""
    import json as _json
    import logging as _logging

    def fake_up(stdout):
        def run(argv, **kwargs):
            assert argv[:4] == ["railway", "up", "--detach", "--json"]
            return subprocess.CompletedProcess(
                argv, 0, stdout=stdout, stderr="")
        return run

    adapter = rr.RailwayCliAdapter()
    with caplog.at_level(_logging.WARNING, logger=rr.__name__):
        monkeypatch.setattr(rr.subprocess, "run", fake_up("{not json"))
        with pytest.raises(rr.SwitchSubmittedUnproven):
            adapter.deploy(Path("."), "a" * 40, _destination())
    assert any("unreadable line in railway up --detach --json" in record.message
               and record.exc_info for record in caplog.records)
    # A logged unreadable line does not block a proven id after it.
    caplog.clear()
    stream = "{not json\n" + _json.dumps(
        {"deploymentId": "synthetic-deployment-new"})
    with caplog.at_level(_logging.WARNING, logger=rr.__name__):
        monkeypatch.setattr(rr.subprocess, "run", fake_up(stream))
        assert adapter.deploy(Path("."), "a" * 40,
                              _destination()) == "synthetic-deployment-new"
    assert any(record.exc_info for record in caplog.records)


def test_unverifiable_deployments_before_switch_zero_switching(release_repo):
    """No deployment snapshot before the switch means the switch could
    never be bound to a new deployment id: refusal, zero deploys."""
    repo, target, _later = release_repo
    adapter = FakeAdapter([CURRENT, target], deployments_sequence=[[]])
    with pytest.raises(rr.DeclaredRefusal):
        _run(repo, target, adapter)
    assert adapter.deploys == []


def test_no_free_operator_command(tmp_path):
    """The old {target} free-command form and the old independent
    --public-url leg are both refused, zero switching."""
    env = {**os.environ, "PYTHON": os.environ.get("PYTHON", "python3")}
    for args in (["a" * 40, "--", "bash", "-c", "echo {target}"],
                 ["a" * 40, "--project-id", "p", "--environment", "production",
                  "--service", "s", "--public-url", "https://synthetic.invalid"],
                 ["a" * 40, "--project-id", "p", "--service", "s"]):
        proc = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True,
                              text=True, env=env, cwd=ROOT)
        assert proc.returncode != 0, args
        assert not (tmp_path / "switched").exists()


def test_release_head_derived_from_release_tree(release_repo):
    from capitalguard.application.services.owner_controls import release_alembic_head

    repo, target, _later = release_repo
    assert release_alembic_head(target, repo=str(repo)) == "20260102_next"
    assert release_alembic_head("d" * 40, repo=str(repo)) is None
    assert release_alembic_head("not-a-sha", repo=str(repo)) is None


# --- One destination identity, proven against the service itself ---

_GOOD_VARIABLES = {
    "DATABASE_URL": SYNTHETIC_DB,
    "RAILWAY_PROJECT_ID": "synthetic-project",
    "RAILWAY_ENVIRONMENT_NAME": "production",
    "RAILWAY_SERVICE_NAME": "synthetic-service",
    "RAILWAY_PUBLIC_DOMAIN": "synthetic-service.up.railway.app",
}
_GOOD_DOMAINS = [{"domain": "synthetic-service.up.railway.app"}]


_DEFAULT = object()


def _resolve(variables=_DEFAULT, domains=_DEFAULT):
    return rr.destination_from_provider(
        "synthetic-project", "production", "synthetic-service",
        dict(_GOOD_VARIABLES) if variables is _DEFAULT else variables,
        list(_GOOD_DOMAINS) if domains is _DEFAULT else domains)


def test_destination_binds_service_database_and_domain():
    destination = _resolve()
    assert destination == _destination()
    assert SYNTHETIC_DB not in repr(destination)  # credential never logged
    assert "synthetic-db.invalid" in destination.describe()


def test_other_services_database_zero_switching(release_repo):
    """Variables echoing a different service identity mean the database
    belongs to another destination: refusal, deploy never called."""
    repo, target, _later = release_repo
    for key, wrong in (("RAILWAY_SERVICE_NAME", "other-service"),
                       ("RAILWAY_PROJECT_ID", "other-project"),
                       ("RAILWAY_ENVIRONMENT_NAME", "staging")):
        variables = {**_GOOD_VARIABLES, key: wrong}
        with pytest.raises(rr.DeclaredRefusal):
            _resolve(variables=variables)
    # And through the whole procedure, with the provider boundary
    # answering for another service:
    class OtherServiceAdapter(FakeAdapter):
        def resolve_destination(self, project_id, environment, service):
            return _resolve(variables={
                **_GOOD_VARIABLES, "RAILWAY_SERVICE_NAME": "other-service"})

    adapter = OtherServiceAdapter([CURRENT, target])
    with pytest.raises(rr.DeclaredRefusal):
        _run(repo, target, adapter)
    assert adapter.deploys == []


def test_readiness_point_not_of_the_service_zero_switching(release_repo):
    """A declared public domain that is not among the target service's
    own domains, or a service with no domain at all: zero switching."""
    repo, target, _later = release_repo
    with pytest.raises(rr.DeclaredRefusal):
        _resolve(variables={**_GOOD_VARIABLES,
                            "RAILWAY_PUBLIC_DOMAIN": "other.up.railway.app"})
    with pytest.raises(rr.DeclaredRefusal):
        _resolve(domains=[])
    with pytest.raises(rr.DeclaredRefusal):
        _resolve(domains=[{"domain": "not a hostname"}])

    class NoDomainAdapter(FakeAdapter):
        def resolve_destination(self, project_id, environment, service):
            return _resolve(domains=[])

    adapter = NoDomainAdapter([CURRENT, target])
    with pytest.raises(rr.DeclaredRefusal):
        _run(repo, target, adapter)
    assert adapter.deploys == []


def test_unverifiable_destination_zero_switching(release_repo, monkeypatch):
    """Missing/unresolved/non-Postgres database, unreadable provider
    answers, and a failing Railway CLI all refuse before any deploy."""
    repo, target, _later = release_repo
    for variables in ({k: v for k, v in _GOOD_VARIABLES.items()
                       if k != "DATABASE_URL"},
                      {**_GOOD_VARIABLES,
                       "DATABASE_URL": "${{Postgres.DATABASE_URL}}"},
                      {**_GOOD_VARIABLES, "DATABASE_URL": "sqlite:///x.db"},
                      "not-a-dict", None):
        with pytest.raises(rr.DeclaredRefusal):
            _resolve(variables=variables)
    with pytest.raises(rr.DeclaredRefusal):
        _resolve(domains={"unexpected": True})

    # The real adapter: provider CLI failure is a declared refusal.
    def failing_cli(*args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="nope")

    monkeypatch.setattr(rr.subprocess, "run", failing_cli)
    with pytest.raises(rr.DeclaredRefusal):
        rr.RailwayCliAdapter().resolve_destination(**DEST)

    class UnverifiableAdapter(FakeAdapter):
        def resolve_destination(self, project_id, environment, service):
            raise rr.DeclaredRefusal("synthetic unverifiable destination")

    adapter = UnverifiableAdapter([CURRENT, target])
    with pytest.raises(rr.DeclaredRefusal):
        _run(repo, target, adapter)
    assert adapter.deploys == []


def test_destination_drift_before_switch_zero_switching(release_repo):
    """The destination is re-proven immediately before the switch:
    if the service's database/domain changed since the check, the
    checked pairing is invalid and nothing switches."""
    repo, target, _later = release_repo
    drifted = _destination(
        database_url="postgresql://synthetic:synthetic@other-db.invalid:5432/synthetic")
    adapter = FakeAdapter([CURRENT, target],
                          destinations=[_destination(), drifted])
    with pytest.raises(rr.DeclaredRefusal):
        _run(repo, target, adapter)
    assert adapter.deploys == []


def test_compatibility_check_uses_destination_database_not_ambient(monkeypatch):
    """The default gate injects the destination service's database over
    any ambient DATABASE_URL, so the checked database is the deploy
    destination's even if the operator shell points elsewhere."""
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs.get("env") or {}
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setenv("DATABASE_URL",
                       "postgresql://ambient:ambient@ambient.invalid/ambient")
    monkeypatch.setattr(rr.subprocess, "run", fake_run)
    assert rr._default_compatibility_check("20260102_next", SYNTHETIC_DB) is True
    assert captured["env"]["DATABASE_URL"] == SYNTHETIC_DB
    assert captured["argv"][-2:] == ["--target-head", "20260102_next"]
