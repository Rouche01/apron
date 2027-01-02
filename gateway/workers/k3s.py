"""k3s WorkerFactory — apply Job templates via kubectl.

Requires:
  - k3s (or any kube API) reachable with KUBECONFIG
  - worker images available to the cluster (import or registry)
  - manifests under deploy/k3s/ (mounted or repo-relative)

Pool calls spawn when reserved seats of a kind are full and BURST_MAX > 0.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from inventory import SeatKind
from seat_auth import mint_seat_token, scrub_seat_token
from workers.base import LiveBurstWorker, SpawnedWorker, WorkerFactoryError

logger = logging.getLogger("computer.gateway.workers.k3s")

DEFAULT_NAMESPACE = "computer-burst"
# B1 host-per-seat: {job}/{seat}/{service} expanded before minting Ingress host + vnc_url.
DEFAULT_VNC_BASE = "http://{job}.localhost"


def _rstrip_origin(value: str) -> str:
    """Strip trailing slashes without turning 'http://' into 'http:'."""
    s = value
    while s.endswith("/") and not s.endswith("://"):
        s = s[:-1]
    return s


class K3sWorkerFactory:
    name = "k3s"

    def __init__(
        self,
        *,
        kubeconfig: str | None = None,
        namespace: str | None = None,
        manifest_dir: str | None = None,
        vnc_base: str | None = None,
        image_desktop: str | None = None,
        image_phone: str | None = None,
        kubectl: str | None = None,
        ready_timeout_sec: float = 180.0,
    ) -> None:
        self._kubeconfig = (
            kubeconfig
            if kubeconfig is not None
            else os.environ.get("KUBECONFIG", "").strip()
        )
        self._namespace = (
            namespace
            or os.environ.get("SEAT_BURST_NAMESPACE", DEFAULT_NAMESPACE)
        ).strip()
        self._manifest_dir = Path(
            manifest_dir
            or os.environ.get(
                "SEAT_BURST_MANIFEST_DIR",
                str(Path(__file__).resolve().parents[2] / "deploy" / "k3s"),
            )
        )
        self._vnc_base = _rstrip_origin(
            vnc_base
            or os.environ.get("GATEWAY_BURST_VNC_BASE", DEFAULT_VNC_BASE)
        )
        self._ingress_class = (
            os.environ.get("SEAT_BURST_INGRESS_CLASS", "nginx").strip() or "nginx"
        )
        self._image_desktop = (
            image_desktop
            or os.environ.get(
                "SEAT_BURST_DESKTOP_IMAGE",
                "apron-worker:local",
            )
        )
        self._image_phone = (
            image_phone
            or os.environ.get(
                "SEAT_BURST_PHONE_IMAGE",
                "apron-phone:local",
            )
        )
        self._kubectl = kubectl or os.environ.get("KUBECTL", "kubectl")
        self._ready_timeout = ready_timeout_sec
        try:
            self._list_timeout = max(
                5.0,
                float(os.environ.get("SEAT_BURST_LIST_TIMEOUT_SEC", "30")),
            )
        except ValueError:
            self._list_timeout = 30.0
        # Control URL after spawn. Placeholders: {service} {namespace} {job}
        # Default cluster DNS. OrbStack Compose: often works as-is once kube API
        # is reachable; override e.g. http://{service}.{namespace}.svc:8000 if needed.
        self._control_url_template = (
            os.environ.get("SEAT_BURST_CONTROL_URL_TEMPLATE", "").strip()
            or "http://{service}.{namespace}.svc.cluster.local:8000"
        )

    def _control_url(self, job_name: str) -> str:
        return (
            self._control_url_template.replace("{service}", job_name)
            .replace("{job}", job_name)
            .replace("{namespace}", self._namespace)
        )

    def _expand_vnc_base(self, *, seat_id: str, job_name: str) -> str:
        """Public Watch origin after {seat}/{job}/{service} substitution."""
        return _rstrip_origin(
            self._vnc_base.replace("{seat}", seat_id)
            .replace("{job}", job_name)
            .replace("{service}", job_name)
        )

    def _vnc_host(self, *, seat_id: str, job_name: str) -> str:
        """Hostname for Ingress rule (must match browser Host for lease vnc_url)."""
        origin = self._expand_vnc_base(seat_id=seat_id, job_name=job_name)
        to_parse = origin if "://" in origin else f"http://{origin}"
        host = (urlparse(to_parse).hostname or "").strip()
        if not host:
            raise WorkerFactoryError(
                f"GATEWAY_BURST_VNC_BASE has no hostname after expand: {origin!r}",
                code="vnc_host_invalid",
            )
        return host

    def _desktop_vnc_url(self, *, seat_id: str, job_name: str) -> str:
        origin = self._expand_vnc_base(seat_id=seat_id, job_name=job_name)
        return f"{origin}/vnc.html?autoconnect=1&resize=scale"

    def _run(
        self,
        args: list[str],
        *,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self._kubectl, *args]
        env = os.environ.copy()
        if self._kubeconfig:
            env["KUBECONFIG"] = self._kubeconfig
        try:
            return subprocess.run(
                cmd,
                check=check,
                capture_output=True,
                text=True,
                timeout=timeout if timeout is not None else 120,
                env=env,
            )
        except FileNotFoundError as e:
            raise WorkerFactoryError(
                f"{self._kubectl} not found on PATH",
                code="kubectl_missing",
            ) from e
        except subprocess.TimeoutExpired as e:
            raise WorkerFactoryError("kubectl timed out", code="kubectl_timeout") from e

    @staticmethod
    def _parse_k8s_time(raw: str | None) -> datetime | None:
        if not raw:
            return None
        text = str(raw).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _pod_ready_for_seat(self, seat_id: str) -> bool:
        r = self._run(
            [
                "get",
                "pods",
                "-n",
                self._namespace,
                "-l",
                f"computer.burst/seat={seat_id}",
                "-o",
                "json",
            ],
            check=False,
            timeout=self._list_timeout,
        )
        if r.returncode != 0:
            return False
        try:
            data = json.loads(r.stdout or "{}")
        except json.JSONDecodeError:
            return False
        for pod in data.get("items") or []:
            status = pod.get("status") or {}
            for cond in status.get("conditions") or []:
                if (
                    cond.get("type") == "Ready"
                    and str(cond.get("status", "")).lower() == "true"
                ):
                    return True
        return False

    def _job_is_ready(self, job: dict) -> bool:
        """Ready = Job still active and at least one Pod Ready."""
        status = job.get("status") or {}
        if int(status.get("succeeded") or 0) > 0:
            return False
        if int(status.get("failed") or 0) > 0:
            return False
        if int(status.get("active") or 0) < 1:
            return False
        labels = (job.get("metadata") or {}).get("labels") or {}
        seat_id = str(labels.get("computer.burst/seat") or "").strip()
        if not seat_id:
            return False
        return self._pod_ready_for_seat(seat_id)

    def list_live(self) -> list[LiveBurstWorker]:
        """List Jobs labeled computer.burst/seat in the burst namespace."""
        if shutil.which(self._kubectl) is None and self._kubectl == "kubectl":
            raise WorkerFactoryError(
                "kubectl not found — install k3s/kubectl or set KUBECTL",
                code="kubectl_missing",
            )
        r = self._run(
            [
                "get",
                "jobs",
                "-n",
                self._namespace,
                "-l",
                "computer.burst/seat",
                "-o",
                "json",
            ],
            check=False,
            timeout=self._list_timeout,
        )
        if r.returncode != 0:
            raise WorkerFactoryError(
                f"kubectl get jobs failed: {(r.stderr or r.stdout).strip()}",
                code="list_failed",
            )
        try:
            data = json.loads(r.stdout or "{}")
        except json.JSONDecodeError as e:
            raise WorkerFactoryError(
                f"kubectl get jobs returned invalid JSON: {e}",
                code="list_failed",
            ) from e

        out: list[LiveBurstWorker] = []
        for job in data.get("items") or []:
            meta = job.get("metadata") or {}
            labels = meta.get("labels") or {}
            seat_id = str(labels.get("computer.burst/seat") or "").strip()
            kind_raw = str(labels.get("computer.burst/kind") or "desktop").strip()
            handle = str(meta.get("name") or "").strip()
            if not seat_id or not handle:
                continue
            kind: SeatKind = "phone" if kind_raw == "phone" else "desktop"
            ready = self._job_is_ready(job)
            if kind == "phone":
                vnc_url = "https://placeholder.invalid/watch"
            else:
                vnc_url = self._desktop_vnc_url(seat_id=seat_id, job_name=handle)
            out.append(
                LiveBurstWorker(
                    seat_id=seat_id,
                    kind=kind,
                    handle=handle,
                    control_url=self._control_url(handle),
                    vnc_url=vnc_url,
                    ready=ready,
                    created_at=self._parse_k8s_time(meta.get("creationTimestamp")),
                )
            )
        logger.info(
            "k3s list_live namespace=%s jobs=%s ready=%s",
            self._namespace,
            len(out),
            sum(1 for w in out if w.ready),
        )
        return out

    def _sanitize_job_name(self, seat_id: str, *, kind: SeatKind) -> str:
        job_name = seat_id.replace("_", "-").lower()
        if kind == "phone":
            allowed = ("phone-burst", "phone-warm")
            if not any(job_name.startswith(p) for p in allowed):
                job_name = f"phone-burst-{job_name}"
        else:
            if not (job_name.startswith("desk-burst") or job_name.startswith("desk-warm")):
                job_name = f"desk-burst-{job_name}"
        job_name = "".join(c if c.isalnum() or c == "-" else "-" for c in job_name)[:63]
        return job_name

    def spawn(
        self,
        kind: SeatKind,
        *,
        seat_id: str,
        seat_work_max_bytes: int | None = None,
    ) -> SpawnedWorker:
        if kind not in ("desktop", "phone"):
            raise WorkerFactoryError(
                f"k3s burst for kind={kind!r} not supported",
                code="kind_unsupported",
            )
        if shutil.which(self._kubectl) is None and self._kubectl == "kubectl":
            raise WorkerFactoryError(
                "kubectl not found — install k3s/kubectl or set KUBECTL",
                code="kubectl_missing",
            )

        if kind == "phone":
            template = self._manifest_dir / "phone-burst-job.yaml.template"
            image = self._image_phone
        else:
            template = self._manifest_dir / "desktop-burst-job.yaml.template"
            image = self._image_desktop

        if not template.is_file():
            raise WorkerFactoryError(
                f"missing manifest template: {template}",
                code="manifest_missing",
            )

        job_name = self._sanitize_job_name(seat_id, kind=kind)
        vnc_host = ""
        if kind == "desktop":
            vnc_host = self._vnc_host(seat_id=seat_id, job_name=job_name)
        # Default matches server/utility.py _DEFAULT_SEAT_WORK_MAX_BYTES (256 MiB).
        work_max = (
            str(int(seat_work_max_bytes))
            if seat_work_max_bytes is not None and seat_work_max_bytes > 0
            else "268435456"
        )
        seat_token = mint_seat_token()
        raw = template.read_text(encoding="utf-8")
        rendered = (
            raw.replace("{{JOB_NAME}}", job_name)
            .replace("{{NAMESPACE}}", self._namespace)
            .replace("{{IMAGE}}", image)
            .replace("{{SEAT_ID}}", seat_id)
            .replace("{{VNC_HOST}}", vnc_host)
            .replace("{{INGRESS_CLASS}}", self._ingress_class)
            .replace("{{SEAT_WORK_MAX_BYTES}}", work_max)
            .replace("{{SEAT_TOKEN}}", seat_token)
        )

        env = os.environ.copy()
        if self._kubeconfig:
            env["KUBECONFIG"] = self._kubeconfig
        try:
            apply = subprocess.run(
                [self._kubectl, "apply", "-f", "-"],
                input=rendered,
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
            )
        except FileNotFoundError as e:
            raise WorkerFactoryError("kubectl not found", code="kubectl_missing") from e

        if apply.returncode != 0:
            detail = scrub_seat_token(
                (apply.stderr or apply.stdout).strip(), seat_token
            )
            raise WorkerFactoryError(
                f"kubectl apply failed: {detail}",
                code="apply_failed",
            )

        # Wait until readinessProbe passes so control :8000 accepts traffic.
        timeout_s = max(1, int(self._ready_timeout))
        wait = self._run(
            [
                "wait",
                "--for=condition=Ready",
                "pod",
                "-n",
                self._namespace,
                "-l",
                f"computer.burst/seat={seat_id}",
                f"--timeout={timeout_s}s",
            ],
            check=False,
        )
        if wait.returncode != 0:
            failed = self._run(
                [
                    "get",
                    "pods",
                    "-n",
                    self._namespace,
                    "-l",
                    f"computer.burst/seat={seat_id}",
                    "-o",
                    "jsonpath={.items[0].status.phase}",
                ],
                check=False,
            )
            phase = (failed.stdout or "").strip() or "unknown"
            self.destroy(job_name)
            if phase in ("Failed", "Succeeded"):
                raise WorkerFactoryError(
                    f"burst pod ended in phase={phase}",
                    code="pod_failed",
                )
            raise WorkerFactoryError(
                f"burst pod not Ready within {timeout_s}s: "
                f"{(wait.stderr or wait.stdout).strip()}",
                code="ready_timeout",
            )

        control_url = self._control_url(job_name)
        if kind == "phone":
            # Replaced by CloudPhoneProvider watch_url after pool provision.
            vnc_url = "https://placeholder.invalid/watch"
        else:
            vnc_url = self._desktop_vnc_url(seat_id=seat_id, job_name=job_name)

        logger.info(
            "k3s spawned %s seat=%s job=%s control=%s vnc_host=%s",
            kind,
            seat_id,
            job_name,
            control_url,
            vnc_host or "-",
        )
        return SpawnedWorker(
            seat_id=seat_id,
            kind=kind,
            control_url=control_url,
            vnc_url=vnc_url,
            handle=job_name,
            seat_token=seat_token,
        )

    def destroy(self, handle: str) -> None:
        name = (handle or "").strip()
        if not name:
            return
        r = self._run(
            ["delete", "job", name, "-n", self._namespace, "--ignore-not-found=true"],
            check=False,
        )
        self._run(
            ["delete", "svc", name, "-n", self._namespace, "--ignore-not-found=true"],
            check=False,
        )
        # Desktop burst Ingress (B1); ignore-not-found for phone / older seats.
        self._run(
            [
                "delete",
                "ingress",
                name,
                "-n",
                self._namespace,
                "--ignore-not-found=true",
            ],
            check=False,
        )
        if r.returncode != 0:
            logger.warning("k3s destroy job=%s: %s", name, (r.stderr or r.stdout).strip())
