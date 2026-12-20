"""Official rollback redeploy: the procedure itself owns the switch,
and one verified destination identity binds all three of its legs.

The operator names only the target release identity plus the Railway
destination identity (project/environment/service). The operator does
NOT name a public URL and does NOT supply a database URL: there is no
independent setting any leg could diverge through. Before anything is
checked or switched, the procedure resolves that one destination
identity against the target service itself, through the official
Railway CLI already used by this repository
(``.github/workflows/railway-manual-deploy.yml``):

* ``railway variable list --project/--environment/--service --json``
  for that exact service -- its own ``DATABASE_URL`` is the database
  the compatibility check runs against (injected over any ambient
  value), and any identity echo the service carries
  (``RAILWAY_PROJECT_ID``/``RAILWAY_ENVIRONMENT_NAME``/
  ``RAILWAY_SERVICE_NAME``) must match the named destination;
* ``railway domain list --project/--environment/--service --json``
  for that exact service -- the readiness point is derived from the
  service's own domains, and a ``RAILWAY_PUBLIC_DOMAIN`` the service
  declares must be one of them.

The result is one frozen :class:`RollbackDestination`. The
compatibility check, both ``/ready`` reads, and the deploy all take
their target from that same object, and the destination is re-resolved
and compared immediately before the switch, so drift between check and
switch is also a declared refusal. Any mismatch, absence, unresolved
reference, or provider failure while resolving/verifying the
destination is a declared refusal with zero switching (exit 2), before
the deploy mechanism is ever called.

The procedure then: pins the target to its full immutable commit SHA,
derives the alembic head from that pinned release's own tree, runs the
schema/owner-controls compatibility check against the destination's
database, materializes exactly that pinned commit in a clean detached
worktree and verifies its HEAD, reads the active build identity from
the destination's ``/ready`` ``build_commit``, switches exactly once
through ``railway up --detach --json`` from the verified worktree to
the same destination, then polls that returned deployment id inside
the same destination together with ``/ready`` and verifies the active
identity afterwards (exit 3 if the switch was attempted once but
identity is not proven).

Two honesty rules bind the switch claim itself. If the destination
already serves the pinned identity, the procedure reports «الهدف مفعّل
بالفعل» and switches nothing -- a no-op is never announced as a switch.
Otherwise the switch call itself must return the deployment id it
created. Only ``railway up --detach --json`` does that: in the
official Railway CLI, the detached JSON path prints one result object
carrying ``deploymentId`` once the build is queued, while the
attached ``--json`` path streams build logs and ends with a bare
status object (``{"status": "success"}``) carrying no deployment id
at all -- a successful submit whose result could then never be
proven. Success therefore requires THAT returned id -- absent from the
destination's pre-switch deployment snapshot, so it cannot be a stale
or foreign deployment -- reaching ``SUCCESS`` in the same destination's
deployment list, together with ``/ready`` reporting the pinned
identity. A new deployment merely appearing in the list proves nothing
about whose request created it, and a matching SHA alone proves
nothing either; a switch call that succeeds but returns no
deployment id is submitted-but-unproven (exit 3): the deployment may
already have been submitted, so it is reported as exactly that and is
never automatically resubmitted.

The provider boundary is :class:`RailwayCliAdapter`; tests substitute a
fake only at that boundary.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_ANY_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_HOSTNAME = re.compile(
    r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


class DeclaredRefusal(Exception):
    """Refusal before any switching (exit 2)."""


class SwitchUnproven(Exception):
    """Switch attempted once; active identity not proven (exit 3)."""


class SwitchSubmittedUnproven(SwitchUnproven):
    """The switch call was started but its result cannot be proven:
    it succeeded (exit 0) yet returned no deployment id, or it timed
    out after submission had begun, so the deployment may already
    have been submitted (exit 3). Distinct from a pre-submit
    refusal/failure: never automatically resubmitted."""


@dataclasses.dataclass(frozen=True)
class RollbackDestination:
    """One destination identity, resolved from the target service
    itself. ``database_url`` is a credential: it is never logged and
    never shown in ``repr``."""

    project_id: str
    environment: str
    service: str
    database_url: str = dataclasses.field(repr=False)
    public_url: str = ""

    def describe(self):
        db_host = urllib.parse.urlsplit(self.database_url).hostname or "?"
        return (f"project={self.project_id} environment={self.environment} "
                f"service={self.service} public={self.public_url} "
                f"database_host={db_host}")


def _destination_refusal(detail):
    return DeclaredRefusal(
        f"رفض معلن: تعذر إثبات هوية وجهة التراجع الواحدة ({detail})؛ صفر تبديل.")


def _domain_names(payload):
    """Domain hostnames from a ``railway domain list --json`` payload,
    tolerating the list/dict shapes the CLI emits; anything else is
    unverifiable, not guessed."""
    items = payload
    if isinstance(payload, dict):
        items = payload.get("domains")
    if not isinstance(items, list):
        raise _destination_refusal("قائمة نطاقات الخدمة غير قابلة للقراءة")
    names = []
    for item in items:
        name = item if isinstance(item, str) else None
        if isinstance(item, dict):
            for key in ("domain", "name", "hostname", "host"):
                if isinstance(item.get(key), str):
                    name = item[key]
                    break
        if not isinstance(name, str):
            raise _destination_refusal("نطاق خدمة غير قابل للقراءة")
        name = name.strip().lower().removeprefix("https://").removeprefix("http://")
        name = name.split("/")[0].split(":")[0]
        if not _HOSTNAME.fullmatch(name):
            raise _destination_refusal("نطاق خدمة مشوه")
        names.append(name)
    return names


def destination_from_provider(project_id, environment, service,
                              variables, domains_payload):
    """Bind one destination from the target service's own provider
    answers. Pure: every mismatch/absence is a declared refusal, so a
    database or readiness point belonging to another service can never
    be paired with this deploy target."""
    if not isinstance(variables, dict):
        raise _destination_refusal("متغيرات الخدمة المستهدفة غير قابلة للقراءة")
    for key, named in (("RAILWAY_PROJECT_ID", project_id),
                       ("RAILWAY_ENVIRONMENT_NAME", environment),
                       ("RAILWAY_SERVICE_NAME", service)):
        echoed = variables.get(key)
        if echoed is not None and str(echoed) != named:
            raise _destination_refusal(
                f"متغيرات الخدمة تخص وجهة أخرى ({key} لا يطابق الوجهة المسماة)")
    database_url = variables.get("DATABASE_URL")
    if not isinstance(database_url, str) or not database_url.strip():
        raise _destination_refusal("الخدمة المستهدفة لا تعلن قاعدة بياناتها")
    database_url = database_url.strip()
    if "${{" in database_url:
        raise _destination_refusal(
            "قاعدة بيانات الخدمة مرجع غير محسوم عند المزود؛ لا تخمين")
    parsed = urllib.parse.urlsplit(database_url)
    if parsed.scheme not in ("postgres", "postgresql", "postgresql+psycopg") \
            or not parsed.hostname:
        raise _destination_refusal("قاعدة بيانات الخدمة ليست PostgreSQL صالحة")
    domains = _domain_names(domains_payload)
    if not domains:
        raise _destination_refusal("الخدمة المستهدفة بلا نطاق عام؛ نقطة الجاهزية مجهولة")
    declared = variables.get("RAILWAY_PUBLIC_DOMAIN")
    if declared is not None:
        declared = str(declared).strip().lower()
        if declared not in domains:
            raise _destination_refusal(
                "نقطة الجاهزية المعلنة لا تنتمي إلى نطاقات الخدمة المستهدفة")
        public_host = declared
    else:
        railway_domains = sorted(d for d in domains
                                 if d.endswith(".up.railway.app"))
        public_host = (railway_domains or sorted(domains))[0]
    return RollbackDestination(
        project_id=project_id, environment=environment, service=service,
        database_url=database_url, public_url=f"https://{public_host}")


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=120)


def pin_identity(target, repo="."):
    """Resolve the operator-named target to its full immutable SHA."""
    if not _ANY_SHA.fullmatch(str(target or "")):
        raise DeclaredRefusal(
            "رفض معلن: حدد هوية إصدار التراجع (SHA) وحدها؛ لا هدف منفصلاً للفحص وآخر للتبديل.")
    resolved = _git(repo, "rev-parse", "--verify", f"{target}^{{commit}}")
    pinned = resolved.stdout.strip()
    if resolved.returncode != 0 or not _FULL_SHA.fullmatch(pinned):
        raise DeclaredRefusal(
            "رفض معلن: هوية إصدار التراجع مجهولة أو غير قابلة للحسم في هذا المستودع؛ صفر تبديل.")
    if len(target) == 40 and pinned != target:
        raise DeclaredRefusal(
            "رفض معلن: الهوية المحسومة لا تطابق الهوية الكاملة المسماة؛ صفر تبديل.")
    return pinned


class RailwayCliAdapter:
    """The one official mechanism: Railway CLI. Destination resolution
    (``variable list`` + ``domain list`` for the named service), the
    switch (``up --detach --json`` from a verified checkout), and the active
    build identity the service itself reports at ``/ready``."""

    def _railway_json(self, *args):
        try:
            proc = subprocess.run(["railway", *args, "--json"],
                                  capture_output=True, text=True, timeout=120)
        except Exception:
            logger.exception(
                "railway CLI invocation failed while resolving the "
                "rollback destination: %s", " ".join(args))
            raise _destination_refusal("تعذر تشغيل Railway CLI الرسمي")
        if proc.returncode != 0:
            raise _destination_refusal(
                f"Railway CLI رفض الاستعلام عن الوجهة (exit {proc.returncode})")
        try:
            return json.loads(proc.stdout)
        except Exception:
            logger.exception(
                "railway CLI answer about the rollback destination is "
                "not readable JSON: %s", " ".join(args))
            raise _destination_refusal("جواب Railway CLI عن الوجهة غير قابل للقراءة")

    def resolve_destination(self, project_id, environment, service):
        """The one destination identity, proven against the target
        service itself before any leg runs."""
        scope = ("--project", project_id, "--environment", environment,
                 "--service", service)
        variables = self._railway_json("variable", "list", *scope)
        domains = self._railway_json("domain", "list", *scope)
        return destination_from_provider(project_id, environment, service,
                                         variables, domains)

    def deployments(self, destination):
        """Deployment (id, status) pairs for the destination service,
        newest first, from the official CLI scoped to the same
        project/environment/service as the deploy. An unreadable or
        failing answer is unverifiable, never guessed."""
        payload = self._railway_json(
            "deployment", "list", "--limit", "20",
            "--project", destination.project_id,
            "--environment", destination.environment,
            "--service", destination.service)
        if not isinstance(payload, list):
            raise _destination_refusal("قائمة نشرات الخدمة غير قابلة للقراءة")
        pairs = []
        for item in payload:
            if not isinstance(item, dict) \
                    or not isinstance(item.get("id"), str) \
                    or not item["id"].strip() \
                    or not isinstance(item.get("status"), str):
                raise _destination_refusal("نشرة خدمة غير قابلة للقراءة")
            pairs.append((item["id"].strip(), item["status"].strip().upper()))
        return pairs

    def deploy(self, worktree, pinned_sha, destination):
        """Switch once; return the deployment id THIS call created.

        ``railway up --detach --json`` is the one official-CLI path
        that returns the deployment id: detached, it prints a single
        JSON result object carrying ``deploymentId`` once the build is
        queued and returns without waiting for the deploy. Attached
        ``--json`` alone streams NDJSON build logs and ends with a
        bare status object carrying no id, so a successful submit
        could never be proven afterwards. The id is read from that
        result object only -- never inferred afterwards from the
        deployment list, where a new entry could belong to another
        request; the caller then polls THAT id inside the pinned
        destination together with ``/ready``. A call that succeeds
        but returns no readable id is submitted-but-unproven, and so
        is a call that times out after submission has begun: losing
        the response does not prove the request never arrived. In
        both cases the deployment may already have been submitted, it
        is reported as exactly that (exit 3), and it is never
        automatically resubmitted -- exactly one submit call."""
        try:
            proc = subprocess.run(
                ["railway", "up", "--detach", "--json",
                 "--project", destination.project_id,
                 "--environment", destination.environment,
                 "--service", destination.service,
                 "--message", f"rollback redeploy {pinned_sha}"],
                cwd=str(worktree), capture_output=True, text=True,
                timeout=1800)
        except subprocess.TimeoutExpired:
            # The submit had already begun when the wait expired, so
            # the request may have reached Railway even though no
            # result came back. That is submitted-but-unproven, not
            # a generic failure and never a reason to resubmit.
            logger.exception(
                "railway up --detach --json timed out after the "
                "submit had begun; the deployment may already have "
                "been submitted and must not be resubmitted")
            raise SwitchSubmittedUnproven(
                "نتيجة غير مثبتة بعد الإرسال: انتهت مهلة استدعاء "
                "التبديل بعد بدء الإرسال، فقد يكون النشر أُرسل فعلاً "
                "وفقدان الرد لا يثبت أن الطلب لم يصل؛ لا يُعلن نجاح "
                "تبديل، ولا إعادة إرسال تلقائية أبداً.")
        if proc.returncode != 0:
            raise SwitchUnproven(
                "فشل معلن: آلية النشر الرسمية (Railway CLI) رفضت التبديل "
                f"(exit {proc.returncode})؛ لم يُثبت تفعيل الهوية المفحوصة، "
                "ولا إعادة إرسال تلقائية.")
        return _deployment_id_from_up_result(proc.stdout)

    def active_build_commit(self, public_url):
        """Full SHA the service reports as serving, or None if unknown.
        ``/ready`` carries ``build_commit`` both on success and in the
        503 detail, so a degraded service still names its identity."""
        url = public_url.rstrip("/") + "/ready"
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except Exception:
                logger.exception(
                    "readiness answer body is not readable JSON: %s", url)
                return None
        except Exception:
            logger.exception("readiness read failed: %s", url)
            return None
        commit = payload.get("build_commit")
        if commit is None and isinstance(payload.get("detail"), dict):
            commit = payload["detail"].get("build_commit")
        return commit if isinstance(commit, str) and _FULL_SHA.fullmatch(commit) else None


def _deployment_id_from_up_result(stdout):
    """Deployment id returned by the ``railway up --detach --json``
    call itself.

    The detached JSON result is the LAST JSON object in the stream
    (any preceding objects are not the result). The id is accepted
    only from the result's own deployment fields; conflicting or
    absent ids are submitted-but-unproven, never guessed from log
    lines or from the deployment list afterwards, and never
    automatically resubmitted."""
    result = None
    for line in str(stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except Exception:
            # A non-JSON line in the result stream is skipped, never
            # silently: it is logged with its context, and the
            # refusal below still stands if no id is proven.
            logger.exception(
                "unreadable line in railway up --detach --json result "
                "stream; skipped, not treated as a deployment id")
            continue
        if isinstance(parsed, dict):
            result = parsed
    candidates = set()
    if isinstance(result, dict):
        for key in ("deploymentId", "deployment_id", "deploymentID"):
            if isinstance(result.get(key), str) and result[key].strip():
                candidates.add(result[key].strip())
        deployment = result.get("deployment")
        if isinstance(deployment, dict) \
                and isinstance(deployment.get("id"), str) \
                and deployment["id"].strip():
            candidates.add(deployment["id"].strip())
        if not candidates and isinstance(result.get("id"), str) \
                and result["id"].strip():
            candidates.add(result["id"].strip())
    if len(candidates) != 1:
        raise SwitchSubmittedUnproven(
            "نتيجة غير مثبتة بعد الإرسال: نجح استدعاء التبديل لكنه لم "
            "يعد بمعرّف نشر واحد قابل للقراءة، فقد يكون النشر أُرسل "
            "فعلاً ولا يمكن إثبات أن أي نشرة ناجحة تخص هذا الطلب؛ "
            "لا يُعلن نجاح تبديل، ولا إعادة إرسال تلقائية أبداً.")
    return candidates.pop()


def _default_compatibility_check(target_head, database_url):
    """Existing gate, reused not duplicated: owner_controls CLI
    ``--rollback-check`` against the derived head, on the destination
    service's own database -- injected over any ambient DATABASE_URL,
    so the checked database can never be a different destination's."""
    import os

    env = {**os.environ, "DATABASE_URL": database_url}
    proc = subprocess.run(
        [sys.executable, "-m", "capitalguard.application.services.owner_controls",
         "--rollback-check", "--target-head", target_head],
        capture_output=True, text=True, timeout=300, env=env)
    if proc.stdout.strip():
        print(proc.stdout.strip())
    return proc.returncode == 0


def rollback_redeploy(target, *, project_id, environment, service,
                      repo=".", adapter=None, compatibility_check=None,
                      verify_timeout=900, verify_interval=15, sleep=time.sleep,
                      log=print):
    """Run the whole official rollback; returns the pinned identity."""
    from capitalguard.application.services.owner_controls import release_alembic_head

    adapter = adapter or RailwayCliAdapter()
    compatibility_check = compatibility_check or _default_compatibility_check

    pinned = pin_identity(target, repo=repo)
    # One destination identity, proven against the target service
    # itself before the compatibility check, the readiness reads, or
    # the deploy -- all three legs derive from this same object.
    destination = adapter.resolve_destination(project_id, environment, service)
    if not isinstance(destination, RollbackDestination) \
            or (destination.project_id, destination.environment,
                destination.service) != (project_id, environment, service):
        raise _destination_refusal("الوجهة المحسومة لا تطابق الوجهة المسماة")
    log(f"هوية وجهة التراجع مثبتة من الخدمة نفسها: {destination.describe()}")

    active_before = adapter.active_build_commit(destination.public_url)
    if active_before is None:
        raise DeclaredRefusal(
            "رفض معلن: هوية الإصدار المفعّل حالياً مجهولة، فلا يمكن "
            "إثبات هوية ما بعد التبديل؛ صفر تبديل.")
    if active_before == pinned:
        # Already serving the target: report the no-op as what it is.
        # Announcing a switch here would claim an activation that
        # never happened.
        log(f"الهدف مفعّل بالفعل: الهوية المفعّلة {active_before} هي هوية "
            "التراجع المثبتة نفسها؛ لا تبديل ولا نشر.")
        return pinned

    target_head = release_alembic_head(pinned, repo=repo)
    if target_head is None:
        raise DeclaredRefusal(
            "رفض معلن: تعذر اشتقاق رأس مخطط إصدار التراجع من شجرته؛ صفر تبديل.")
    if not compatibility_check(target_head, destination.database_url):
        raise DeclaredRefusal(
            "رفض معلن: فحص توافق التراجع رفض الهدف المثبت؛ صفر تبديل.")

    with tempfile.TemporaryDirectory(prefix="cg-rollback-") as tmp:
        worktree = Path(tmp) / "release"
        added = _git(repo, "worktree", "add", "--detach", str(worktree), pinned)
        if added.returncode != 0:
            raise DeclaredRefusal(
                "رفض معلن: تعذر تجهيز شجرة الإصدار المثبت للتبديل؛ صفر تبديل.")
        try:
            head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
            if head != pinned:
                raise DeclaredRefusal(
                    "رفض معلن: هوية الشجرة الجاهزة للتبديل لا تطابق الهوية "
                    "المفحوصة المثبتة؛ صفر تبديل.")
            # Re-prove the same destination immediately before the
            # switch: drift in the service's database or domains
            # since the check invalidates the checked pairing.
            reverified = adapter.resolve_destination(
                project_id, environment, service)
            if reverified != destination:
                raise _destination_refusal(
                    "وجهة الخدمة تغيرت بين الفحص والتبديل")
            # Snapshot the destination's deployment ids immediately
            # before the switch: the id the switch call returns must
            # be absent from this snapshot, or it is a stale/foreign
            # deployment and proves nothing about this request.
            # No snapshot, no switch.
            deployments_before = adapter.deployments(destination)
            if not deployments_before:
                raise _destination_refusal(
                    "لا نشرات مثبتة للخدمة قبل التبديل؛ ربط التبديل "
                    "بمعرّف نشر جديد متعذر")
            deployment_ids_before = {dep_id for dep_id, _ in deployments_before}
            log(f"فحص توافق التراجع ناجح للهدف المثبت {pinned} "
                f"(رأس المخطط {target_head})؛ المفعّل حالياً {active_before}؛ "
                "تنفيذ التبديل الرسمي إليه نفسه مرة واحدة.")
            requested_deployment_id = adapter.deploy(
                worktree, pinned, destination)
            if not isinstance(requested_deployment_id, str) \
                    or not requested_deployment_id.strip():
                raise SwitchSubmittedUnproven(
                    "نتيجة غير مثبتة بعد الإرسال: استدعاء التبديل لم يعد "
                    "بمعرّف النشر الذي أنشأه، فقد يكون النشر أُرسل فعلاً "
                    "ولا يمكن إثبات أن أي نشرة ناجحة تخص هذا الطلب؛ "
                    "لا يُعلن نجاح تبديل، ولا إعادة إرسال تلقائية أبداً.")
            requested_deployment_id = requested_deployment_id.strip()
            if requested_deployment_id in deployment_ids_before:
                raise SwitchUnproven(
                    "فشل معلن: معرّف النشر العائد من استدعاء التبديل "
                    f"{requested_deployment_id} كان موجوداً قبل الطلب، "
                    "فلا يثبت تفعيلاً بهذا الطلب؛ لا يُعلن نجاح تبديل، "
                    "ولا إعادة إرسال تلقائية.")
            log(f"معرّف النشر العائد من استدعاء التبديل نفسه: "
                f"{requested_deployment_id}؛ التحقق من حالته داخل "
                "الوجهة المثبتة مع /ready.")
        finally:
            _git(repo, "worktree", "remove", "--force", str(worktree))

    deadline = verify_timeout
    while True:
        active_after = adapter.active_build_commit(destination.public_url)
        try:
            deployments_after = adapter.deployments(destination)
        except DeclaredRefusal:
            logger.exception(
                "deployment list unreadable while verifying the "
                "returned deployment id %s in the pinned destination; "
                "treated as not yet proven, never as success",
                requested_deployment_id)
            deployments_after = []
        # Success is bound to the deployment id the switch call
        # itself returned, verified inside the same pinned
        # destination -- never to a new deployment merely appearing
        # in the list (it could be another request's), and never to
        # a matching SHA alone.
        requested_status = dict(deployments_after).get(
            requested_deployment_id)
        if requested_status == "SUCCESS" and active_after == pinned:
            log(f"التبديل مثبت: نشرة الطلب نفسه {requested_deployment_id} "
                f"ناجحة داخل الوجهة المثبتة، والهوية المفعّلة "
                f"{active_after} تطابق الهوية المفحوصة المثبتة.")
            return pinned
        if requested_status in ("FAILED", "CRASHED", "REMOVED"):
            raise SwitchUnproven(
                "فشل معلن: نشرة الطلب نفسه "
                f"{requested_deployment_id} انتهت {requested_status}؛ "
                "لم يثبت تفعيل الهوية المفحوصة، ونجاح أي نشرة أخرى "
                "لا يغير ذلك.")
        if deadline <= 0:
            raise SwitchUnproven(
                "فشل معلن: نُفذ التبديل مرة واحدة لكن نشرة الطلب نفسه "
                f"{requested_deployment_id} لم تثبت ناجحة داخل الوجهة "
                f"المثبتة (حالتها: {requested_status or 'غير ظاهرة'}) "
                f"مع هوية مفعّلة مطابقة ({active_after or 'مجهولة'} "
                f"مقابل المفحوصة {pinned})؛ لا يُعلن نجاح تبديل.")
        sleep(min(verify_interval, deadline))
        deadline -= verify_interval


def _cli(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="redeploy_previous_release")
    parser.add_argument("target", help="target release SHA (the only identity)")
    parser.add_argument("--project-id", required=True,
                        help="Railway project of the one destination")
    parser.add_argument("--environment", required=True,
                        help="Railway environment of the one destination")
    parser.add_argument("--service", required=True,
                        help="Railway service of the one destination; its own "
                             "database and domains are resolved from it -- "
                             "no --public-url or DATABASE_URL is accepted")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--verify-timeout", type=int, default=900)
    args = parser.parse_args(argv)
    try:
        rollback_redeploy(args.target, project_id=args.project_id,
                          environment=args.environment, service=args.service,
                          repo=args.repo, verify_timeout=args.verify_timeout)
    except DeclaredRefusal as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except SwitchUnproven as exc:
        print(str(exc), file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
