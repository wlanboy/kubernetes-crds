"""Kubernetes data collection — core: namespaces, CRDs, adoption."""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, cast

import urllib3
from kubernetes import client, config
from kubernetes.client import (
    V1CustomResourceDefinitionList,
    V1NamespaceList,
)
from kubernetes.client.exceptions import ApiException

logger = logging.getLogger(__name__)

# Max concurrent API calls when fanning a single group/version out across namespaces.
_MAX_WORKERS = 10

# Per-request timeout (seconds) for every Kubernetes API call. Without this, a
# misbehaving apiserver (e.g. a CRD with a broken conversion webhook — the
# apiserver's watch-cache reflector for that resource can hang indefinitely
# trying to reach it, even for unrelated namespaces/versions) blocks the
# underlying HTTP call forever: the generated client only wraps SSL errors
# into ApiException, so a read timeout otherwise never surfaces at all.
_REQUEST_TIMEOUT = 30

# Pseudo-namespace under which cluster-scoped resources' instance counts are
# recorded, since they have no real namespace to key by.
CLUSTER_SCOPE = "(cluster)"

# Pseudo-namespace under which a failed cluster-wide list of a namespaced
# resource is recorded in fetch_errors (the count is unknown for every
# namespace, not for one in particular).
ALL_NAMESPACES = "(all namespaces)"

# Ask the apiserver for metadata only (PartialObjectMetadataList) instead of
# full object bodies — counting needs nothing else. The trailing plain
# application/json lets servers without metadata-only support (e.g. some
# aggregated APIs) answer with the full list instead of 406 Not Acceptable.
_METADATA_ONLY_HEADERS = {
    "Accept": "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json",
}


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

def load_config(*, verify_ssl: bool = True) -> None:
    """Load kubeconfig (in-cluster first, then local ~/.kube/config).

    If ``verify_ssl`` is False, TLS certificate verification is disabled for
    all subsequent API calls (equivalent to ``kubectl``/``oc``
    ``--insecure-skip-tls-verify``) — useful against clusters with
    self-signed certificates.
    """
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()

    # Retrying a request that failed because the apiserver itself is stuck
    # (e.g. its watch-cache reflector is wedged behind a broken CRD conversion
    # webhook) just multiplies _REQUEST_TIMEOUT by the retry count instead of
    # helping — one attempt per call is enough given callers already treat a
    # timeout as "no data available" and move on.
    cfg = client.Configuration.get_default_copy()
    cfg.retries = 0  # pyright: ignore[reportAttributeAccessIssue]  # stub types this as None-only
    if not verify_ssl:
        cfg.verify_ssl = False
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    client.Configuration.set_default(cfg)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GroupVersionResource:
    """The (group, version, plural) triple identifying a custom resource type
    — travels together through every listing/counting call below."""
    group: str
    version: str
    plural: str


# ---------------------------------------------------------------------------
# Namespace listing
# ---------------------------------------------------------------------------

def get_namespaces() -> list[str]:
    v1 = client.CoreV1Api()
    ns_list = cast(V1NamespaceList, v1.list_namespace(_request_timeout=_REQUEST_TIMEOUT))
    return [
        ns.metadata.name for ns in (ns_list.items or [])
        if ns.metadata is not None and ns.metadata.name is not None
    ]


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _custom_list(custom: client.CustomObjectsApi, gvr: GroupVersionResource, *,
                 namespace: str | None) -> dict[str, Any]:
    if namespace is not None:
        result = custom.list_namespaced_custom_object(
            group=gvr.group, version=gvr.version, namespace=namespace, plural=gvr.plural,
            _request_timeout=_REQUEST_TIMEOUT, _headers=_METADATA_ONLY_HEADERS,
        )
    else:
        result = custom.list_cluster_custom_object(
            group=gvr.group, version=gvr.version, plural=gvr.plural,
            _request_timeout=_REQUEST_TIMEOUT, _headers=_METADATA_ONLY_HEADERS,
        )
    return cast(dict[str, Any], result)


def _count_instances_by_namespace(
    custom: client.CustomObjectsApi, gvr: GroupVersionResource, *, namespaces: list[str],
    cluster_wide: bool = False,
) -> tuple[dict[str, int], dict[str, str]]:
    """Count instances of a namespaced gvr, broken down by namespace.

    With ``cluster_wide`` set, a single list across all namespaces is tried
    first and grouped by ``metadata.namespace`` — one request instead of one
    per namespace. Only if that is forbidden (403, e.g. a user with RBAC in
    some namespaces only) does it fall back to listing each of ``namespaces``
    separately. Any other failure of the cluster-wide list (timeout, 5xx) is
    recorded under ALL_NAMESPACES rather than retried per namespace, which
    would just repeat the same failure once per namespace.

    Returns (counts, errors): ``errors`` maps namespace -> failure reason for
    namespaces where the count could not be determined at all, so callers can
    tell "confirmed zero instances" apart from "instance count unknown".
    """
    if cluster_wide:
        try:
            resp = _custom_list(custom, gvr, namespace=None)
        except ApiException as e:
            if e.status != 403:
                return {}, _cluster_wide_error(gvr, e)
            logger.debug(
                "Cluster-wide list of %s/%s %s forbidden, falling back to per-namespace lists",
                gvr.group, gvr.version, gvr.plural,
            )
        except urllib3.exceptions.HTTPError as e:
            return {}, _cluster_wide_error(gvr, e)
        else:
            return _group_by_namespace(resp.get("items", [])), {}

    return _count_per_namespace(custom, gvr, namespaces=namespaces)


def _cluster_wide_error(gvr: GroupVersionResource, e: Exception) -> dict[str, str]:
    logger.debug(
        "Failed to list %s/%s %s across all namespaces: %s", gvr.group, gvr.version, gvr.plural, e,
    )
    return {ALL_NAMESPACES: _error_reason(e)}


def _group_by_namespace(items: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        ns = (item.get("metadata") or {}).get("namespace")
        if ns:
            counts[ns] = counts.get(ns, 0) + 1
    return counts


def _count_per_namespace(
    custom: client.CustomObjectsApi, gvr: GroupVersionResource, *, namespaces: list[str],
) -> tuple[dict[str, int], dict[str, str]]:
    """One list call per namespace, run concurrently."""
    if not namespaces:
        return {}, {}

    def _count(ns: str) -> tuple[str, int | None, str | None]:
        try:
            resp = _custom_list(custom, gvr, namespace=ns)
            return ns, len(resp.get("items", [])), None
        except (ApiException, urllib3.exceptions.HTTPError) as e:
            logger.debug(
                "Failed to list %s/%s %s in namespace %s: %s",
                gvr.group, gvr.version, gvr.plural, ns, e,
            )
            return ns, None, _error_reason(e)

    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(namespaces))) as pool:
        results = list(pool.map(_count, namespaces))

    counts = {ns: count for ns, count, _ in results if count}
    errors = {ns: error for ns, _, error in results if error is not None}
    return counts, errors


def _count_cluster_scoped_instances(
    custom: client.CustomObjectsApi, gvr: GroupVersionResource,
) -> tuple[dict[str, int], dict[str, str]]:
    """Count gvr instances for a cluster-scoped resource (no namespace to fan
    out over). Returns (counts, errors) keyed by CLUSTER_SCOPE, matching the
    shape of _count_instances_by_namespace so callers can treat both the same."""
    try:
        resp = _custom_list(custom, gvr, namespace=None)
        count = len(resp.get("items", []))
        return ({CLUSTER_SCOPE: count} if count else {}), {}
    except (ApiException, urllib3.exceptions.HTTPError) as e:
        logger.debug(
            "Failed to list %s/%s %s (cluster-scoped): %s", gvr.group, gvr.version, gvr.plural, e,
        )
        return {}, {CLUSTER_SCOPE: _error_reason(e)}


def _error_reason(e: Exception) -> str:
    """Short, human-readable description of an API failure. ApiException.reason
    is a concise HTTP reason phrase ("Forbidden", "Too Many Requests"); str(e)
    on the exception itself would dump the full response headers and body."""
    return getattr(e, "reason", None) or str(e)


def _describe_conversion_webhook(conversion: Any) -> tuple[str | None, bool]:
    """Return (target, ca_bundle_present) describing where a Webhook conversion
    strategy sends conversion requests — either a cluster-internal Service
    (name.namespace:port/path) or an external URL."""
    webhook = getattr(conversion, "webhook", None)
    client_config = getattr(webhook, "client_config", None)
    if client_config is None:
        return None, False

    service = getattr(client_config, "service", None)
    if service is not None:
        port = service.port or 443
        path = service.path or ""
        target = f"{service.name}.{service.namespace}:{port}{path}"
    else:
        target = getattr(client_config, "url", None)

    return target, bool(getattr(client_config, "ca_bundle", None))


# ---------------------------------------------------------------------------
# CRD listing across all versions
# ---------------------------------------------------------------------------

@dataclass
class CRDVersionInfo:
    version: str
    served: bool
    storage: bool
    deprecated: bool = False
    deprecation_warning: str | None = None
    # Only filled for the version instances are counted through (the storage
    # version, see _counting_version); empty for every other version, since a
    # list call on those would return the same objects again, just converted.
    instances_by_namespace: dict[str, int] = field(default_factory=dict)
    # Namespace (or "(cluster)" for cluster-scoped resources) -> failure reason,
    # for namespaces where the instance count could not be fetched at all (e.g.
    # apiserver timeout). Distinct from a namespace simply having zero instances.
    fetch_errors: dict[str, str] = field(default_factory=dict)

    @property
    def total_instances(self) -> int:
        return sum(self.instances_by_namespace.values())


@dataclass
class CRDVersionedInfo:
    name: str           # e.g. certificates.cert-manager.io
    group: str
    kind: str
    plural: str
    namespaced: bool
    versions: list[CRDVersionInfo] = field(default_factory=list)
    # Versions the API server still has objects persisted as (CRD status.storedVersions).
    stored_versions: list[str] = field(default_factory=list)
    # spec.conversion.strategy: "None" or "Webhook". Webhook conversion means
    # reading/writing non-storage versions depends on an external webhook being
    # reachable — worth flagging separately from the per-version served/storage flags.
    conversion_strategy: str = "None"
    # spec.conversion.webhook.clientConfig — where the conversion webhook is reached,
    # either a cluster-internal Service or an external URL. Only meaningful when
    # conversion_strategy is "Webhook"; not verified for actual reachability.
    conversion_webhook_target: str | None = None
    conversion_webhook_ca_bundle_present: bool = False
    # status.conditions[type=Established/NamesAccepted]. A CRD stuck at False here
    # never became usable (e.g. a names conflict) — it shows up in list_custom_resource_definition()
    # like any other CRD, but every API call against it will fail.
    established: bool = True
    names_accepted: bool = True
    established_message: str | None = None
    names_accepted_message: str | None = None

    @property
    def total_instances(self) -> int:
        return sum(v.total_instances for v in self.versions)

    @property
    def storage_version(self) -> str | None:
        return next((v.version for v in self.versions if v.storage), None)

    @property
    def pending_migration_versions(self) -> list[str]:
        """Stored versions other than the current storage version — objects still
        persisted under these have not been migrated and block their removal."""
        current = self.storage_version
        return [v for v in self.stored_versions if v != current]


def _counting_version(versions: list[Any]) -> str | None:
    """Pick the one version through which a CRD's instances are counted.

    A list call against any served version returns *all* objects of the
    resource, converted to that version by the API server, so counting every
    served version would report the same objects once per version (and, with
    a conversion webhook, convert all of them once per version). Counting
    once through the storage version avoids both; if the storage version is
    not served, the first served version is used instead.
    """
    served = [v for v in versions if v.served]
    storage = next((v for v in served if v.storage), None)
    chosen = storage or next(iter(served), None)
    return chosen.name if chosen is not None else None


def get_crd_versions(namespace: str | None = None) -> list[CRDVersionedInfo]:
    """List every CRD together with all of its API versions and the instance
    count broken down by namespace.

    Instances are counted once per CRD, through the storage version (see
    ``_counting_version``); only that version carries ``instances_by_namespace``
    and ``fetch_errors``. Which version clients actually use cannot be told
    from a list call — see ``status.storedVersions`` and the API server metric
    ``apiserver_requested_deprecated_apis`` for that.

    If ``namespace`` is given, only namespaced CRDs are inspected and only
    instances in that namespace are counted (cluster-scoped CRDs have no
    per-namespace instances and are skipped). If ``namespace`` is ``None``,
    every namespace in the cluster is scanned and cluster-scoped CRDs are
    included under the pseudo-namespace ``"(cluster)"``.
    """
    ext = client.ApiextensionsV1Api()
    custom = client.CustomObjectsApi()

    namespaces_to_scan = [namespace] if namespace is not None else get_namespaces()

    crd_list = cast(
        V1CustomResourceDefinitionList,
        ext.list_custom_resource_definition(_request_timeout=_REQUEST_TIMEOUT),
    )
    result: list[CRDVersionedInfo] = []

    for crd in (crd_list.items or []):
        if crd.metadata is None or crd.metadata.name is None:
            continue
        spec = crd.spec
        is_namespaced = spec.scope == "Namespaced"

        if not is_namespaced and namespace is not None:
            continue

        status = getattr(crd, "status", None)
        conversion = getattr(spec, "conversion", None)
        conditions = {c.type: c for c in (getattr(status, "conditions", None) or [])}
        established_cond = conditions.get("Established")
        names_accepted_cond = conditions.get("NamesAccepted")
        webhook_target, webhook_ca_bundle_present = _describe_conversion_webhook(conversion)
        info = CRDVersionedInfo(
            name=crd.metadata.name,
            group=spec.group,
            kind=spec.names.kind,
            plural=spec.names.plural,
            namespaced=is_namespaced,
            stored_versions=list(getattr(status, "stored_versions", None) or []),
            conversion_strategy=getattr(conversion, "strategy", None) or "None",
            conversion_webhook_target=webhook_target,
            conversion_webhook_ca_bundle_present=webhook_ca_bundle_present,
            established=established_cond is None or established_cond.status == "True",
            names_accepted=names_accepted_cond is None or names_accepted_cond.status == "True",
            established_message=established_cond.message
            if established_cond is not None and established_cond.status != "True" else None,
            names_accepted_message=names_accepted_cond.message
            if names_accepted_cond is not None and names_accepted_cond.status != "True" else None,
        )

        counted_version = _counting_version(spec.versions or [])
        for v in (spec.versions or []):
            vinfo = CRDVersionInfo(
                version=v.name, served=v.served, storage=v.storage,
                deprecated=bool(getattr(v, "deprecated", False)),
                deprecation_warning=getattr(v, "deprecation_warning", None),
            )

            if v.name == counted_version:
                gvr = GroupVersionResource(group=spec.group, version=v.name, plural=spec.names.plural)
                if is_namespaced:
                    vinfo.instances_by_namespace, vinfo.fetch_errors = _count_instances_by_namespace(
                        custom, gvr, namespaces=namespaces_to_scan, cluster_wide=namespace is None,
                    )
                else:
                    vinfo.instances_by_namespace, vinfo.fetch_errors = _count_cluster_scoped_instances(
                        custom, gvr,
                    )

            info.versions.append(vinfo)

        result.append(info)

    return sorted(result, key=lambda i: (i.group, i.kind))
