"""Counting custom-resource instances through the dynamic CustomObjectsApi,
shared by crds.py (CRDs) and oc.py (OpenShift aggregated APIs)."""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, cast

import urllib3
from kubernetes import client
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
REQUEST_TIMEOUT = 30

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


@dataclass(frozen=True)
class GroupVersionResource:
    """The (group, version, plural) triple identifying a custom resource type
    — travels together through every listing/counting call below."""
    group: str
    version: str
    plural: str



def _custom_list(custom: client.CustomObjectsApi, gvr: GroupVersionResource, *,
                 namespace: str | None) -> dict[str, Any]:
    if namespace is not None:
        result = custom.list_namespaced_custom_object(
            group=gvr.group, version=gvr.version, namespace=namespace, plural=gvr.plural,
            _request_timeout=REQUEST_TIMEOUT, _headers=_METADATA_ONLY_HEADERS,
        )
    else:
        result = custom.list_cluster_custom_object(
            group=gvr.group, version=gvr.version, plural=gvr.plural,
            _request_timeout=REQUEST_TIMEOUT, _headers=_METADATA_ONLY_HEADERS,
        )
    return cast(dict[str, Any], result)


def count_instances_by_namespace(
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


def count_cluster_scoped_instances(
    custom: client.CustomObjectsApi, gvr: GroupVersionResource,
) -> tuple[dict[str, int], dict[str, str]]:
    """Count gvr instances for a cluster-scoped resource (no namespace to fan
    out over). Returns (counts, errors) keyed by CLUSTER_SCOPE, matching the
    shape of count_instances_by_namespace so callers can treat both the same."""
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
