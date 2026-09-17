import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock


def _load_invoke_module(monkeypatch):
    repo_root = Path(__file__).resolve().parents[4]

    quart = ModuleType("quart")
    quart.make_response = lambda *a, **kw: None
    quart.jsonify = lambda *a, **kw: None
    monkeypatch.setitem(sys.modules, "quart", quart)

    pandas_mod = ModuleType("pandas")
    pandas_mod.DataFrame = type("DataFrame", (), {})
    monkeypatch.setitem(sys.modules, "pandas", pandas_mod)

    deepdoc = ModuleType("deepdoc")
    deepdoc.__path__ = []
    monkeypatch.setitem(sys.modules, "deepdoc", deepdoc)
    deepdoc_parser = ModuleType("deepdoc.parser")
    deepdoc_parser.HtmlParser = MagicMock
    monkeypatch.setitem(sys.modules, "deepdoc.parser", deepdoc_parser)
    monkeypatch.setitem(sys.modules, "xgboost", ModuleType("xgboost"))

    common_pkg = ModuleType("common")
    common_pkg.__path__ = [str(repo_root / "common")]
    monkeypatch.setitem(sys.modules, "common", common_pkg)

    constants_mod = ModuleType("common.constants")

    class _RetCode:
        SUCCESS = 0
        EXCEPTION_ERROR = 100

    constants_mod.RetCode = _RetCode
    monkeypatch.setitem(sys.modules, "common.constants", constants_mod)

    conn_spec = importlib.util.spec_from_file_location("common.connection_utils", repo_root / "common" / "connection_utils.py")
    conn_mod = importlib.util.module_from_spec(conn_spec)
    monkeypatch.setitem(sys.modules, "common.connection_utils", conn_mod)
    conn_spec.loader.exec_module(conn_mod)

    agent_pkg = ModuleType("agent")
    agent_pkg.__path__ = [str(repo_root / "agent")]
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)

    agent_settings = ModuleType("agent.settings")
    agent_settings.FLOAT_ZERO = 1e-8
    agent_settings.PARAM_MAXDEPTH = 5
    monkeypatch.setitem(sys.modules, "agent.settings", agent_settings)

    component_pkg = ModuleType("agent.component")
    component_pkg.__path__ = [str(repo_root / "agent" / "component")]
    monkeypatch.setitem(sys.modules, "agent.component", component_pkg)

    base_spec = importlib.util.spec_from_file_location("agent.component.base", repo_root / "agent" / "component" / "base.py")
    base_mod = importlib.util.module_from_spec(base_spec)
    monkeypatch.setitem(sys.modules, "agent.component.base", base_mod)
    base_spec.loader.exec_module(base_mod)

    invoke_spec = importlib.util.spec_from_file_location("agent.component.invoke", repo_root / "agent" / "component" / "invoke.py")
    invoke_mod = importlib.util.module_from_spec(invoke_spec)
    monkeypatch.setitem(sys.modules, "agent.component.invoke", invoke_mod)
    invoke_spec.loader.exec_module(invoke_mod)

    return invoke_mod


def _make_invoke(
    module,
    *,
    headers,
    custom_header,
    max_retries=0,
    method="get",
    url="http://example.com",
    variables=None,
    delay_after_error=0,
    fail_on_http_error=None,
):
    canvas = MagicMock()
    canvas.get_variable_value = MagicMock(return_value="")
    canvas.is_canceled = MagicMock(return_value=False)

    param = module.InvokeParam.__new__(module.InvokeParam)
    param.url = url
    param.method = method
    param.headers = headers
    param.variables = variables or []
    param.proxy = ""
    param.timeout = 60
    param.clean_html = False
    param.datatype = "json"
    param.max_retries = max_retries
    param.delay_after_error = delay_after_error
    param.fail_on_http_error = fail_on_http_error
    param.outputs = {}
    param.inputs = {}
    param.custom_header = custom_header

    inst = module.Invoke.__new__(module.Invoke)
    inst._canvas = canvas
    inst._param = param
    inst._id = "invoke_test"
    return inst


def test_custom_headers_override_static_trace_headers(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(
        module,
        headers=json.dumps(
            {
                "traceparent": "00-11111111111111111111111111111111-2222222222222222-01",
                "X-Trace-Id": "1" * 32,
                "X-Static": "static",
            }
        ),
        custom_header={
            "traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01",
            "X-Trace-Id": "a" * 32,
        },
    )
    mock_get = MagicMock(return_value=_response(200, "ok"))
    monkeypatch.setattr(module.requests, "get", mock_get)

    invoke._invoke()

    headers = mock_get.call_args[1]["headers"]
    assert headers["traceparent"] == "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01"
    assert headers["X-Trace-Id"] == "a" * 32
    assert headers["X-Static"] == "static"


def _response(status_code, text, *, headers=None):
    response = MagicMock()
    response.status_code = status_code
    response.reason = "test reason"
    response.text = text
    response.content = text.encode()
    response.headers = headers or {}
    return response


def test_generic_http_422_preserves_legacy_body_passthrough_by_default(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(module, headers="", custom_header={}, max_retries=2)
    mock_get = MagicMock(return_value=_response(422, '{"detail":"legacy branch data"}'))
    monkeypatch.setattr(module.requests, "get", mock_get)

    result = invoke._invoke()

    assert result == '{"detail":"legacy branch data"}'
    assert mock_get.call_count == 1
    assert invoke.error() in ("", None)


def test_medlink_sync_http_422_is_failure_without_retry_or_body_leak(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(
        module,
        headers="",
        custom_header={},
        max_retries=2,
        method="post",
        url="http://medlink/api/v1/sync/chunks",
        variables=[{"key": "chunks", "value": [{"id": "chunk-1"}]}],
    )
    mock_post = MagicMock(return_value=_response(422, '{"detail":"patient-sensitive-body"}'))
    monkeypatch.setattr(module.requests, "post", mock_post)

    invoke._invoke()

    assert mock_post.call_count == 1
    assert invoke.error().startswith("SYNC_HTTP_422:")
    assert "patient-sensitive-body" not in invoke.error()
    assert invoke.output("result") in ("", None)


def test_http_5xx_retries_and_can_recover(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(
        module,
        headers="",
        custom_header={},
        max_retries=1,
        fail_on_http_error=True,
    )
    mock_get = MagicMock(
        side_effect=[
            _response(503, "temporarily unavailable"),
            _response(200, '{"success":true}'),
        ]
    )
    monkeypatch.setattr(module.requests, "get", mock_get)

    result = invoke._invoke()

    assert mock_get.call_count == 2
    assert result == '{"success":true}'
    assert invoke.error() in ("", None)


def test_http_5xx_sets_error_after_retries_are_exhausted(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(
        module,
        headers="",
        custom_header={},
        max_retries=1,
        fail_on_http_error=True,
    )
    mock_get = MagicMock(return_value=_response(503, "temporarily unavailable"))
    monkeypatch.setattr(module.requests, "get", mock_get)

    invoke._invoke()

    assert mock_get.call_count == 2
    assert invoke.error().startswith("HTTP 503:")
    assert invoke.output("result") in ("", None)


def test_generic_post_without_idempotency_key_does_not_retry_5xx(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(
        module,
        headers="",
        custom_header={},
        max_retries=2,
        method="post",
        fail_on_http_error=True,
    )
    mock_post = MagicMock(return_value=_response(503, "write may already have committed"))
    monkeypatch.setattr(module.requests, "post", mock_post)

    invoke._invoke()

    assert mock_post.call_count == 1
    assert invoke.error().startswith("HTTP 503:")


def test_idempotent_post_can_retry_5xx_and_recover(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(
        module,
        headers=json.dumps({"Idempotency-Key": "request-1"}),
        custom_header={},
        max_retries=1,
        method="post",
        fail_on_http_error=True,
    )
    mock_post = MagicMock(
        side_effect=[
            _response(503, "temporarily unavailable"),
            _response(200, '{"success":true}'),
        ]
    )
    monkeypatch.setattr(module.requests, "post", mock_post)

    result = invoke._invoke()

    assert mock_post.call_count == 2
    assert result == '{"success":true}'
    assert invoke.error() in ("", None)


def test_retryable_get_honors_retry_after(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(
        module,
        headers="",
        custom_header={},
        max_retries=1,
        delay_after_error=1,
        fail_on_http_error=True,
    )
    mock_get = MagicMock(
        side_effect=[
            _response(429, "rate limited", headers={"Retry-After": "3"}),
            _response(200, "ok"),
        ]
    )
    sleep = MagicMock()
    monkeypatch.setattr(module.requests, "get", mock_get)
    monkeypatch.setattr(module.time, "sleep", sleep)

    assert invoke._invoke() == "ok"

    sleep.assert_called_once_with(3.0)


def test_medlink_sync_rejects_partial_200_response(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(
        module,
        headers="",
        custom_header={},
        method="post",
        url="http://medlink/api/v1/sync/chunks",
        variables=[{"key": "chunks", "value": [{"id": "chunk-1"}]}],
    )
    mock_post = MagicMock(
        return_value=_response(
            200,
            '{"status":"partial","synced_chunks":0,"failed":[{"chunk_id":"chunk-1"}]}',
        )
    )
    monkeypatch.setattr(module.requests, "post", mock_post)

    invoke._invoke()

    assert invoke.error().startswith("SYNC_APPLICATION_FAILURE:")


def test_medlink_sync_accepts_success_when_receiver_reports_its_own_count(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    chunks = [{"id": f"chunk-{index}"} for index in range(20)]
    invoke = _make_invoke(
        module,
        headers="",
        custom_header={},
        method="post",
        url="http://medlink/api/v1/sync/chunks",
        variables=[{"key": "chunks", "value": chunks}],
    )
    body = '{"status":"ok","synced_chunks":19,"failed":[]}'
    mock_post = MagicMock(return_value=_response(200, body))
    monkeypatch.setattr(module.requests, "post", mock_post)

    assert invoke._invoke() == body

    assert invoke.error() in ("", None)
    assert mock_post.call_args.kwargs["json"]["chunks"] == chunks


def test_medlink_sync_accepts_complete_200_response(monkeypatch):
    module = _load_invoke_module(monkeypatch)
    invoke = _make_invoke(
        module,
        headers="",
        custom_header={},
        method="post",
        url="http://medlink/api/v1/sync/chunks",
        variables=[{"key": "chunks", "value": [{"id": "chunk-1"}]}],
    )
    body = '{"status":"ok","synced_chunks":1,"failed":[]}'
    mock_post = MagicMock(return_value=_response(200, body))
    monkeypatch.setattr(module.requests, "post", mock_post)

    assert invoke._invoke() == body
    assert invoke.error() in ("", None)
