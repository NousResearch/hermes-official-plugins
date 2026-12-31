import json
from pathlib import Path

import pytest

from hermes_security import tools
from hermes_security.errors import PolicyDenied
from hermes_security.plugin import plugin
from tests.plugin_host import refused, tool_handler


class FakeService:
    def __init__(self):
        self.calls = []
        self.result = {"scanId": "scan_test"}
        self.error = None

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if self.error:
                raise self.error
            return self.result
        return call


def invoke(service, suffix, args):
    return json.loads(tool_handler(service, "security_scan_" + suffix)(args))


def test_the_model_sees_the_published_schemas():
    published = json.loads((Path(__file__).parents[1] / "fixtures/plugin/tool-schemas.json").read_text(encoding="utf-8"))
    assert [{"name": tool.name, **tool.schema} for tool in plugin.tools] == published
    assert {tool.toolset for tool in plugin.tools} == {"security"}


@pytest.mark.parametrize("suffix,sent,forwarded", [
    ("submit_worker_result", {"payload": '{"scanId": "s"}'}, {"payload": {"scanId": "s"}}),
    ("record_chains", {"scan_id": "s", "explanations": '{"c": {}}'}, {"scan_id": "s", "explanations": {"c": {}}}),
    ("checkpoint", {"scan_id": "s", "coverage": {"unit": "u"}, "blocked": "True"},
     {"scan_id": "s", "coverage": [{"unit": "u"}], "blocked": True}),
    ("record_validations", {"scan_id": "s", "plans": ['{"kind": "http-probe"}']},
     {"scan_id": "s", "plans": [{"kind": "http-probe"}], "user_authorized": False}),
    ("start", {"path": "/repo", "dependency_check": "true"},
     {"path": "/repo", "dependency_check": True}),
])
def test_values_sent_as_text_are_repaired_as_before(suffix, sent, forwarded):
    service = FakeService()
    assert invoke(service, suffix, sent)["ok"]
    assert service.calls[0][2] == forwarded


@pytest.mark.parametrize("suffix,args", [
    ("submit_worker_result", {"payload": "not json"}), ("submit_worker_result", {"payload": "[1]"}),
    ("checkpoint", {"scan_id": "s", "coverage": ["not json"]}), ("start", {"path": "/repo", "dependency_check": "maybe"}),
    ("start", {"path": "/repo", "context": None}), ("start", {"path": "/repo", "planner": 5}),
    ("start", {"path": "/repo", "context": "x" * 8001}), ("export", {"scan_id": "s", "fmt": "pdf"})])
def test_values_that_cannot_be_repaired_never_reach_the_service(suffix, args):
    service = FakeService()
    assert refused(tool_handler(service, "security_scan_" + suffix)(args))
    assert not service.calls


def test_only_the_arguments_the_model_sent_are_forwarded():
    service = FakeService()
    invoke(service, "start", {"path": "/repo"})
    assert service.calls[0] == ("start_scan", (), {"path": "/repo"})


def test_input_size_limit_keeps_its_own_error():
    service = FakeService()
    result = invoke(service, "submit_worker_result", {"payload": {"notes": "x" * tools.MAX_INPUT_BYTES}})
    assert result == {"ok": False, "error": {"code": "invalid_input", "message": "Arguments exceed the 2 MiB limit"}}
    assert not service.calls


def test_validation_never_authorizes():
    service = FakeService()
    assert invoke(service, "record_validations", {"scan_id": "s", "plans": []})["ok"]
    assert service.calls[-1][2]["user_authorized"] is False
    for key in ("user_authorized", "origins", "created_by", "grant", "allowLocalValidation"):
        assert refused(tool_handler(service, "security_scan_record_validations")({"scan_id": "s", key: True}))
    assert len(service.calls) == 1


@pytest.mark.parametrize("extra", [
    {"allow_tests": True}, {"allowLocalValidation": True},
    {"safety_level": "local-safe"}, {"safety_level": "active-authorized"},
    {"user_authorized": True}, {"authorization_source": "dashboard"},
])
def test_agent_start_cannot_assert_runtime_authorization(extra):
    service = FakeService()
    assert refused(tool_handler(service, "security_scan_start")({"path": "/repo", **extra}))
    assert not service.calls


def test_agent_start_forwards_only_static_mode():
    service = FakeService()
    assert invoke(service, "start", {"path": "/repo"})["ok"]
    # No agent option can turn runtime tests on; the service default stays static.
    assert service.calls[-1] == ("start_scan", (), {"path": "/repo"})


@pytest.mark.parametrize("extra", [
    {"allow_tests": True}, {"allowLocalValidation": True},
    {"safety_level": "local-safe"}, {"user_authorized": True},
    {"authorization_source": "dashboard"},
])
def test_run_tool_rejects_authority_options_as_defense_in_depth(extra):
    service = FakeService()
    result = json.loads(tools.run_tool("start", {"path": "/repo", **extra}, lambda: service))
    assert result["ok"] is False and result["error"]["code"] == "policy_denied"
    assert not service.calls


def test_errors_do_not_leak_unexpected_exception():
    service = FakeService()
    service.error = PolicyDenied("No authorization")
    assert invoke(service, "get", {"scan_id": "s"}) == {
        "ok": False, "error": {"code": "policy_denied", "message": "No authorization"}}
    service.error = RuntimeError("private file contents")
    result = invoke(service, "get", {"scan_id": "s"})
    assert result["error"]["code"] == "internal_error"
    assert "private" not in json.dumps(result)


def test_result_cap_stays_valid_json():
    from hermes_security.tools import MAX_RESULT_CHARS
    service = FakeService()
    service.result = {"items": ["x" * 70000]}
    raw = tool_handler(service, "security_scan_get")({"scan_id": "s"})
    assert len(raw) <= MAX_RESULT_CHARS
    result = json.loads(raw)
    assert result["ok"] and result["truncated"] and result["pagination_hint"]
    assert result["scan_id"] == "s"
    assert result["offset"] == 0
    service.result = {"scanId": "new_scan", "snapshotDigest": "sha256:abc", "methodologyVersion": "m1",
                      "submit": {"tool": "security_scan_submit_worker_result"}, "secret_blob": "y" * 600,
                      "packets": [{"packetId": "pkt_" + str(i), "files": ["x" * 70000]} for i in range(3)]}
    raw = tool_handler(service, "security_scan_start")({"path": "/repo"})
    result = json.loads(raw)
    assert len(raw) <= MAX_RESULT_CHARS and result["scan_id"] == "new_scan" and result["result_omitted"]
    # The truncated envelope keeps the small header an agent needs to continue; bulk and long values stay out.
    header = result["header"]
    assert header["scanId"] == "new_scan" and header["snapshotDigest"] == "sha256:abc"
    assert header["methodologyVersion"] == "m1" and header["submit"]["tool"] == "security_scan_submit_worker_result"
    assert header["packetIds"] == ["pkt_0", "pkt_1", "pkt_2"]
    assert "secret_blob" not in header and "packets" not in header and "summary" in result["pagination_hint"]


@pytest.mark.parametrize("suffix,args,method", [
    ("start", {"path": "/repo"}, "start_scan"),
    ("get", {"scan_id": "s", "limit": 2, "offset": 1}, "get_scan"),
    ("checkpoint", {"scan_id": "s", "coverage": []}, "checkpoint"),
    ("submit_worker_result", {"payload": {"scanId": "s"}}, "submit_worker_result"),
    ("record_chains", {"scan_id": "s", "explanations": {}}, "record_chains"),
    ("finalize", {"scan_id": "s"}, "finalize"),
    ("cancel", {"scan_id": "s"}, "cancel"),
    ("export", {"scan_id": "s", "fmt": "json"}, "export"),
])
def test_tools_forward(suffix, args, method):
    service = FakeService()
    assert invoke(service, suffix, args)["ok"]
    assert service.calls[-1][0] == method


@pytest.mark.parametrize("args", [None, [], {}, {"scan_id": 7}, {"scan_id": "s", "limit": True},
                                      {"scan_id": "s", "offset": -1}, {"scan_id": "s", "unknown": 1}])
def test_bad_arguments(args):
    service = FakeService()
    assert refused(tool_handler(service, "security_scan_get")(args))
    assert not service.calls


def _coverage(count):
    return {"files": {"total": 1, "reviewed": 1,
                      "excluded": [{"path": f"node_modules/@acme/package-name-{i:04d}/dist/esm/internal/index.js",
                                    "reason": "vendored"} for i in range(count)],
                      "excludedTotal": 600, "excludedByReason": {"vendored": 600}, "excludedTruncated": True},
            "units": [], "gaps": [], "standards": {"pad": "x" * 20000}}


def _coverage_calls(coverage):
    return [("get", {"scan_id": "s", "section": "coverage"}, coverage, lambda r: r),
            ("checkpoint", {"scan_id": "s", "coverage": []}, {"scanId": "s", "recorded": 0, "coverage": coverage},
             lambda r: r["coverage"])]


def test_oversized_coverage_drops_listed_exclusions():
    from hermes_security.tools import MAX_RESULT_CHARS
    coverage = _coverage(500)
    assert len(json.dumps({"ok": True, "result": coverage})) > MAX_RESULT_CHARS
    for suffix, args, fake_result, pick in _coverage_calls(coverage):
        service = FakeService()
        service.result = fake_result
        before = json.dumps(fake_result)
        result = invoke(service, suffix, args)
        assert result["ok"] and "result_omitted" not in result
        files = pick(result["result"])["files"]
        assert files["excluded"] == [] and files["excludedTruncated"] is True
        assert files["excludedTotal"] == 600 and files["excludedByReason"] == {"vendored": 600}
        assert json.dumps(fake_result) == before


def test_small_coverage_keeps_listed_exclusions():
    coverage = _coverage(3)
    for suffix, args, fake_result, pick in _coverage_calls(coverage):
        service = FakeService()
        service.result = fake_result
        assert pick(invoke(service, suffix, args)["result"])["files"]["excluded"] == coverage["files"]["excluded"]


def test_oversized_other_section_is_still_omitted():
    service = FakeService()
    service.result = _coverage(500)
    assert invoke(service, "get", {"scan_id": "s", "section": "activity"})["result_omitted"]
