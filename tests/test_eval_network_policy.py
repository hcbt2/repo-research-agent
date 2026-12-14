import ctypes as c
from types import SimpleNamespace

import pytest

from scripts import windows_eval_network as network


def recorder(monkeypatch, *, reject_filter=False):
    calls, rules = [], []

    def open_engine(_server, _rpc, _identity, session, handle):
        calls.append("open")
        assert c.cast(session, c.POINTER(network.Session)).contents.flags == 1
        c.cast(handle, c.POINTER(c.c_void_p)).contents.value = 47
        return 0

    def record(name):
        def call(handle, *_args):
            assert handle.value == 47
            calls.append(name)
            return 0
        return call

    def add_filter(handle, rule, _descriptor, ident):
        assert handle.value == 47
        rule = c.cast(rule, c.POINTER(network.Filter)).contents
        assert rule.flags == 0
        assert rule.action.kind == network.FWP_ACTION_BLOCK
        conditions = [(bytes(entry.key), entry.match, entry.value.kind, entry.value.data.ptr)
                      for entry in rule.conditions[:rule.count]]
        rules.append((bytes(rule.layer), conditions))
        c.cast(ident, c.POINTER(c.c_uint64)).contents.value = len(rules)
        return 5 if reject_filter else 0

    api = SimpleNamespace(FwpmEngineOpen0=open_engine, FwpmEngineClose0=record("close"),
                          FwpmTransactionBegin0=record("begin"), FwpmTransactionCommit0=record("commit"),
                          FwpmSubLayerAdd0=record("sublayer"), FwpmFilterAdd0=add_filter)
    monkeypatch.setattr(network.c, "WinDLL", lambda _: api, raising=False)
    return calls, rules


def test_network_policy_is_package_scoped_and_limited_to_one_ipv4_tcp_port(monkeypatch):
    calls, rules = recorder(monkeypatch)
    with network.restrict_package_network(1234, 38123) as ids:
        assert ids == [1, 2, 3, 4]
        assert calls == ["open", "begin", "sublayer", "commit"]
    assert calls[-1] == "close"
    assert all(conditions[0] == (bytes(network.PACKAGE_ID), 0, 13, 1234) for _, conditions in rules)
    assert rules[0][1][1] == (bytes(network.REMOTE_ADDRESS), network.NOT_EQUAL, 3, 0x7F000001)
    assert rules[1][1][1] == (bytes(network.PROTOCOL), network.NOT_EQUAL, 1, 6)
    assert rules[2][1][1] == (bytes(network.REMOTE_PORT), network.NOT_EQUAL, 2, 38123)
    assert rules[3] == (bytes(network.AUTH_CONNECT_V6), rules[0][1][:1])


def test_rejected_filter_closes_dynamic_session_before_policy_can_be_used(monkeypatch):
    calls, _ = recorder(monkeypatch, reject_filter=True)
    with pytest.raises(OSError, match="FwpmFilterAdd0"):
        with network.restrict_package_network(1234, 38123):
            pytest.fail("incomplete policy escaped the transaction")
    assert calls == ["open", "begin", "sublayer", "close"]
