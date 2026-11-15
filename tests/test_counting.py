from __future__ import annotations

from unittest.mock import MagicMock

import counting


class TestCustomList:
    def test_namespaced_calls_list_namespaced_custom_object(self):
        custom = MagicMock()
        gvr = counting.GroupVersionResource(group="g", version="v1", plural="things")
        counting._custom_list(custom, gvr, namespace="ns1")

        custom.list_namespaced_custom_object.assert_called_once_with(
            group="g", version="v1", namespace="ns1", plural="things",
            _request_timeout=counting.REQUEST_TIMEOUT,
            _headers=counting._METADATA_ONLY_HEADERS,
        )
        custom.list_cluster_custom_object.assert_not_called()

    def test_cluster_scoped_calls_list_cluster_custom_object(self):
        custom = MagicMock()
        gvr = counting.GroupVersionResource(group="g", version="v1", plural="things")
        counting._custom_list(custom, gvr, namespace=None)

        custom.list_cluster_custom_object.assert_called_once_with(
            group="g", version="v1", plural="things",
            _request_timeout=counting.REQUEST_TIMEOUT,
            _headers=counting._METADATA_ONLY_HEADERS,
        )
        custom.list_namespaced_custom_object.assert_not_called()
