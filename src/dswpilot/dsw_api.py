"""High-level Alibaba Cloud STS, AIWorkspace, and PAI-DSW API client."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from dswpilot.aliyun_v3 import AliyunV3Client
from dswpilot.config import ProfileConfig
from dswpilot.errors import FatalApiError, TransientApiError

STS_VERSION = "2015-04-01"
AIWORKSPACE_VERSION = "2021-02-04"
PAIdsw_VERSION = "2022-01-01"

STARTING_STATES = frozenset(
    {
        "Starting",
        "Queuing",
        "Creating",
        "EnvPreparing",
        "ResourceAllocating",
        "Recovering",
    }
)
STOPPED_STATES = frozenset({"Stopped", "Failed"})
STOPPABLE_STATES = frozenset({"Running", *STARTING_STATES})

INSTANCE_ID_RE = re.compile(r"^dsw-[a-zA-Z0-9]+$")
REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")


def validate_instance_id(instance_id: str) -> str:
    clean = instance_id.strip()
    if not INSTANCE_ID_RE.fullmatch(clean):
        raise FatalApiError(f"Invalid DSW InstanceId: {instance_id!r}")
    return clean


def validate_region(region: str) -> str:
    clean = region.strip()
    if not REGION_RE.fullmatch(clean):
        raise FatalApiError(f"Invalid Alibaba Cloud region ID: {region!r}")
    return clean


@dataclass(frozen=True)
class CallerIdentity:
    user_id: str
    account_id: str
    arn: str
    identity_type: str


@dataclass(frozen=True)
class WorkspaceInfo:
    workspace_id: str
    workspace_name: str
    display_name: str
    status: str

    @property
    def label(self) -> str:
        name = self.display_name or self.workspace_name or self.workspace_id
        return f"{name} ({self.workspace_id})"


class DswApiClient:
    """Owner-scoped PAI-DSW OpenAPI wrapper backed by zero-dependency V3 signing."""

    def __init__(self, profile: ProfileConfig, *, timeout: float = 12.0) -> None:
        self.profile = profile
        self.region = validate_region(profile.region)
        self.workspace_id = profile.workspace_id
        self.v3 = AliyunV3Client(
            access_key_id=profile.access_key_id,
            access_key_secret=profile.access_key_secret,
            sts_token=profile.sts_token,
            proxy=profile.effective_proxy(),
            timeout=timeout,
        )

    @property
    def sts_host(self) -> str:
        return f"sts.{self.region}.aliyuncs.com"

    @property
    def aiworkspace_host(self) -> str:
        return f"aiworkspace.{self.region}.aliyuncs.com"

    @property
    def dsw_host(self) -> str:
        return f"pai-dsw.{self.region}.aliyuncs.com"

    def get_caller_identity(self) -> CallerIdentity:
        reply = self.v3.request(
            host=self.sts_host,
            method="POST",
            path="/",
            action="GetCallerIdentity",
            version=STS_VERSION,
        )
        uid = str(reply.get("UserId") or "").strip()
        account_id = str(reply.get("AccountId") or "").strip()
        arn = str(reply.get("Arn") or "").strip()
        id_type = str(reply.get("IdentityType") or "").strip()
        if not uid:
            raise FatalApiError("STS GetCallerIdentity did not return a valid UserId.")
        return CallerIdentity(
            user_id=uid,
            account_id=account_id,
            arn=arn,
            identity_type=id_type,
        )

    def list_workspaces(self) -> list[WorkspaceInfo]:
        reply = self.v3.request(
            host=self.aiworkspace_host,
            method="GET",
            path="/api/v1/workspaces",
            action="ListWorkspaces",
            version=AIWORKSPACE_VERSION,
            query={"PageNumber": 1, "PageSize": 50, "Status": "ENABLED", "ModuleList": "PAI"},
        )
        raw_list = reply.get("Workspaces")
        if not isinstance(raw_list, list):
            return []
        workspaces: list[WorkspaceInfo] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            wid = str(item.get("WorkspaceId") or "").strip()
            if not wid:
                continue
            workspaces.append(
                WorkspaceInfo(
                    workspace_id=wid,
                    workspace_name=str(item.get("WorkspaceName") or "").strip(),
                    display_name=str(item.get("DisplayName") or "").strip(),
                    status=str(item.get("Status") or "").strip(),
                )
            )
        return workspaces

    def list_instances(
        self,
        *,
        all_visible: bool = False,
        owner_uid: str | None = None,
        workspace_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        ws = (workspace_id if workspace_id is not None else self.workspace_id).strip()
        uid = None if all_visible else (owner_uid or self.get_caller_identity().user_id)

        rows: list[dict[str, Any]] = []
        total = 0
        page = 1
        page_size = 100

        while True:
            query: dict[str, Any] = {
                "ResourceId": "ALL",
                "PageSize": page_size,
                "PageNumber": page,
            }
            if ws:
                query["WorkspaceId"] = ws
            if uid:
                query["CreateUserId"] = uid

            reply = self.v3.request(
                host=self.dsw_host,
                method="GET",
                path="/api/v2/instances",
                action="ListInstances",
                version=PAIdsw_VERSION,
                query=query,
            )
            batch = reply.get("Instances")
            batch_total = reply.get("TotalCount")
            if not isinstance(batch, list) or not isinstance(batch_total, int):
                raise TransientApiError("ListInstances did not return a valid instance list.")
            total = batch_total
            rows.extend(item for item in batch if isinstance(item, dict))
            if not batch or len(rows) >= total or page >= 20:
                break
            page += 1

        return rows, total

    def get_instance(self, instance_id: str) -> dict[str, Any]:
        iid = validate_instance_id(instance_id)
        return self.v3.request(
            host=self.dsw_host,
            method="GET",
            path=f"/api/v2/instances/{iid}",
            action="GetInstance",
            version=PAIdsw_VERSION,
        )

    def get_instance_verified(
        self,
        instance_id: str,
        owner_uid: str,
        *,
        enforce_owner: bool = True,
    ) -> dict[str, Any]:
        iid = validate_instance_id(instance_id)
        info = self.get_instance(iid)
        if info.get("InstanceId") != iid:
            raise FatalApiError(f"Instance verification failed: mismatched ID for {iid}.")
        if enforce_owner and owner_uid and str(info.get("UserId") or "") != owner_uid:
            raise FatalApiError(
                f"Refusing to operate on {instance_id}: instance is not owned by the active account."
            )
        if self.workspace_id and str(info.get("WorkspaceId") or "") != self.workspace_id:
            raise FatalApiError(
                f"Refusing to operate on {instance_id}: instance belongs to workspace "
                f"{info.get('WorkspaceId')}, expected {self.workspace_id}."
            )
        status = str(info.get("Status") or "")
        if not re.fullmatch(r"[A-Za-z]+", status):
            raise FatalApiError(f"Unexpected instance status {status!r} for {instance_id}.")
        return info

    def resolve_instance(
        self,
        target: str,
        *,
        owner_uid: str | None = None,
        allow_shared: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        uid = owner_uid or self.get_caller_identity().user_id
        if INSTANCE_ID_RE.fullmatch(target):
            return uid, self.get_instance_verified(target, uid, enforce_owner=not allow_shared)
        rows, _ = self.list_instances(all_visible=allow_shared, owner_uid=uid)
        matched = select_instance_from_rows(target, rows)
        iid = str(matched["InstanceId"])
        return uid, self.get_instance_verified(iid, uid, enforce_owner=not allow_shared)

    def start_instance(self, instance_id: str) -> dict[str, Any]:
        reply = self.v3.request(
            host=self.dsw_host,
            method="PUT",
            path=f"/api/v2/instances/{instance_id}/start",
            action="StartInstance",
            version=PAIdsw_VERSION,
        )
        if reply.get("InstanceId") and reply.get("InstanceId") != instance_id:
            raise TransientApiError(f"StartInstance returned unexpected InstanceId for {instance_id}.")
        return reply

    def stop_instance(self, instance_id: str) -> dict[str, Any]:
        reply = self.v3.request(
            host=self.dsw_host,
            method="PUT",
            path=f"/api/v2/instances/{instance_id}/stop",
            action="StopInstance",
            version=PAIdsw_VERSION,
        )
        if reply.get("InstanceId") and reply.get("InstanceId") != instance_id:
            raise TransientApiError(f"StopInstance returned unexpected InstanceId for {instance_id}.")
        return reply

    def get_instance_events(self, instance_id: str, *, max_events: int = 20) -> list[str]:
        reply = self.v3.request(
            host=self.dsw_host,
            method="GET",
            path=f"/api/v2/instances/{instance_id}/events",
            action="GetInstanceEvents",
            version=PAIdsw_VERSION,
            query={"MaxEventsNum": max_events, "Reverse": True},
        )
        events = reply.get("Events")
        if not isinstance(events, list):
            return []
        return [str(ev) for ev in events]

    def update_instance_ssh_public_key(
        self,
        instance_id: str,
        public_key: str,
        *,
        current_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update SSHPublicKey on the instance's port-22 forward config via UpdateInstance.

        Preserves existing non-readonly UserVpc and ForwardInfos fields, and never stops
        or restarts a running instance automatically.
        """
        iid = validate_instance_id(instance_id)
        info = current_info or self.get_instance(iid)
        raw_vpc = info.get("UserVpc")
        user_vpc: dict[str, Any] = (
            {k: v for k, v in raw_vpc.items() if v is not None and k != "ForwardInfos"}
            if isinstance(raw_vpc, dict)
            else {}
        )
        raw_forwards = list((raw_vpc or {}).get("ForwardInfos") or []) if isinstance(raw_vpc, dict) else []

        updated_forwards: list[dict[str, Any]] = []
        found_ssh = False
        for item in raw_forwards:
            if not isinstance(item, dict):
                continue
            entry = {
                k: v
                for k, v in item.items()
                if k != "ConnectInfo" and v is not None
            }
            if str(entry.get("ForwardPort")) == "22":
                entry["Enable"] = True
                entry["SSHPublicKey"] = public_key.strip()
                found_ssh = True
            updated_forwards.append(entry)

        if not found_ssh:
            updated_forwards.append(
                {
                    "Enable": True,
                    "ForwardPort": "22",
                    "SSHPublicKey": public_key.strip(),
                }
            )

        user_vpc["ForwardInfos"] = updated_forwards
        body: dict[str, Any] = {"UserVpc": user_vpc}
        return self.v3.request(
            host=self.dsw_host,
            method="PUT",
            path=f"/api/v2/instances/{iid}",
            action="UpdateInstance",
            version=PAIdsw_VERSION,
            json_body=body,
        )


def select_instance_from_rows(target: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve an instance by exact InstanceId first, then exact/case-insensitive name."""
    by_id = [r for r in rows if r.get("InstanceId") == target]
    if len(by_id) == 1:
        return by_id[0]

    by_name = [r for r in rows if r.get("InstanceName") == target]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        choices = ", ".join(str(r.get("InstanceId")) for r in by_name)
        raise FatalApiError(
            f"Multiple instances named {target!r} found; specify an InstanceId instead: {choices}"
        )

    ci_name = [
        r for r in rows if str(r.get("InstanceName") or "").lower() == target.lower()
    ]
    if len(ci_name) == 1:
        return ci_name[0]
    if len(ci_name) > 1:
        choices = ", ".join(
            f"{r.get('InstanceName')} ({r.get('InstanceId')})" for r in ci_name
        )
        raise FatalApiError(
            f"Multiple instances match {target!r} (case-insensitive): {choices}"
        )

    available = ", ".join(
        f"{r.get('InstanceName')} ({r.get('InstanceId')})" for r in rows
    )
    if available:
        raise FatalApiError(f"Instance {target!r} not found. Available: {available}")
    raise FatalApiError(f"Instance {target!r} not found (no instances in this scope).")


def _compact_memory(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return re.sub(r"(?i)gb$", "G", text)


def describe_instance_spec(info: dict[str, Any]) -> str:
    """Format a compact hardware summary (GPU count/type or ECS spec) from API metadata."""
    req = info.get("RequestedResource")
    if isinstance(req, dict):
        gpu = req.get("GPU")
        gpu_type = str(req.get("GPUType") or "").strip()
        cpu = str(req.get("CPU") or "").strip()
        mem = _compact_memory(req.get("Memory"))
        if gpu and str(gpu) != "0":
            if gpu_type:
                return f"{gpu}x {gpu_type}"
            if cpu and mem:
                return f"{gpu} GPU ({cpu}C/{mem})"
            if cpu:
                return f"{gpu} GPU ({cpu}C)"
            return f"{gpu} GPU"
        if cpu or mem:
            return f"{cpu or '?'}C / {mem or '?'}"
    ecs = str(info.get("EcsSpec") or "").strip()
    if ecs:
        return ecs
    return "-"
