"""界面接口对照的测试。

前半是对照程序自己的测试（认地址、认方式、比地址），这些要过。
最后一个只是把「界面调了、后端还没有」的清单报出来：别的块还在陆续补，所以标成预期不过（xfail），不拦整套测试。
"""
from __future__ import annotations

import pytest

from tests.contract.web_routes import (
    UNKNOWN,
    Call,
    compare,
    extract_calls,
    path_matches,
    render,
    routes_of,
    web_calls,
)


def calls_of(src: str) -> list[tuple[str, str]]:
    return [(c.method, c.path) for c in extract_calls(src, "x.tsx")]


def test_plain_helpers_give_method_and_path():
    src = """
    import { get, post, put, del, patch, upload, sse } from '../lib/api';
    const a = () => get<Row[]>('/api/users');
    post('/api/users', body); put("/api/roles/1", b); del(`/api/users/${id}`);
    patch<X>(`/api/users/${u.id}/active`, {}); upload('/api/documents', form);
    for await (const e of sse('/api/chat/completions', body, signal)) {}
    """
    assert calls_of(src) == [
        ("GET", "/api/users"),
        ("POST", "/api/users"),
        ("PUT", "/api/roles/1"),
        ("DELETE", "/api/users/{}"),
        ("PATCH", "/api/users/{}/active"),
        ("POST", "/api/documents"),
        ("POST", "/api/chat/completions"),
    ]


def test_query_string_is_dropped():
    src = """
    get(`/api/signups${all ? '?all=true' : ''}`);
    get(`/api/audit?page=${page}&q=${encodeURIComponent(q)}`);
    get(`/api/documents${qs}`);
    get(`/api/generate/translated/${id}.docx`);
    """
    assert calls_of(src) == [
        ("GET", "/api/signups"),
        ("GET", "/api/audit"),
        ("GET", "/api/documents"),
        ("GET", "/api/generate/translated/{}.docx"),
    ]


def test_comments_are_ignored():
    src = """
    // get('/api/old')
    /* post('/api/older') */
    const u = 'http://x/y'; get('/api/now');
    """
    assert calls_of(src) == [("GET", "/api/now")]


def test_renamed_import_and_api_with_method():
    src = """
    import { patch as patchReq, api } from '../../lib/api';
    patchReq(`/api/ppt-templates/admin/${t.id}`, { enabled: true });
    api('/api/things', { method: 'DELETE' });
    api<Blob>('/api/things/export', { raw: true });
    x.open('POST', '/api/drive/files');
    """
    assert calls_of(src) == [
        ("PATCH", "/api/ppt-templates/admin/{}"),
        ("DELETE", "/api/things"),
        ("GET", "/api/things/export"),
        ("POST", "/api/drive/files"),
    ]


def test_base_constant_is_joined():
    src = """
    const base = `/api/browser/${sessionId}/t/${tab}`;
    post(`${base}/ticket`, {});
    fetchBlobUrl(`${base}/shot?rev=${rev}`);
    """
    assert calls_of(src) == [
        ("POST", "/api/browser/{}/t/{}/ticket"),
        ("GET", "/api/browser/{}/t/{}/shot"),
    ]


def test_address_used_as_value_has_unknown_method():
    src = """
    const src = `/api/generate/translated/${data.taskId}.docx`;
    <AuthImage src={`/api/files/${docId}/images/${im.id}`} />
    """
    assert sorted(calls_of(src)) == [
        (UNKNOWN, "/api/files/{}/images/{}"),
        (UNKNOWN, "/api/generate/translated/{}.docx"),
    ]


def test_path_matching():
    assert path_matches("/api/users/{}", "/api/users/{user_id}")
    assert path_matches("/api/users/me", "/api/users/{user_id}")
    assert not path_matches("/api/users/{}/password", "/api/users/{user_id}")
    assert path_matches("/api/x/{}.docx", "/api/x/{task_id}.docx")
    assert not path_matches("/api/x/{}.pdf", "/api/x/{task_id}.docx")
    assert path_matches("/api/review/{}", "/api/review/approve")
    assert path_matches("/api/files/a/b/c", "/api/files/{rest:path}")
    assert not path_matches("/api/users", "/api/users/{user_id}")


def test_compare_sorts_into_three_kinds():
    routes = [("GET", "/api/users"), ("POST", "/api/users"), ("GET", "/api/users/me"), ("PUT", "/api/users/{user_id}")]
    calls = [
        Call("a.tsx", 1, "GET", "/api/users"),
        Call("a.tsx", 2, "DELETE", "/api/users/{}"),
        Call("a.tsx", 3, "GET", "/api/nothing"),
        Call("a.tsx", 4, "GET", "/api/users/me"),
        Call("a.tsx", 5, UNKNOWN, "/api/users/{}"),
    ]
    got = {v.call.line: (v.status, v.backend) for v in compare(calls, routes)}
    assert got == {
        1: ("matched", "/api/users"),
        2: ("method", "/api/users/me"),
        3: ("missing", ""),
        4: ("matched", "/api/users/me"),
        5: ("matched", "/api/users/me"),
    }


def test_web_source_is_found_and_login_is_matched(app):
    """真的去读 web/src：至少要能找出登录这几个，而且后端有。"""
    calls = web_calls()
    assert len(calls) > 100
    verdicts = compare(calls, routes_of(app))
    login = [v for v in verdicts if v.call.path == "/api/auth/login"]
    assert login and all(v.status == "matched" for v in login)
    assert "## 总数" in render(verdicts, routes_of(app))


def test_report_what_backend_lacks(app):
    """只报告，不拦：界面调了而后端还没有（或方式对不上）的接口清单。"""
    verdicts = compare(web_calls(), routes_of(app))
    missing = sorted({(v.call.method, v.call.path) for v in verdicts if v.status == "missing"})
    wrong = sorted({(v.call.method, v.call.path, v.backend) for v in verdicts if v.status == "method"})
    if not missing and not wrong:
        return
    lines = [f"界面调了、后端还没有的接口 {len(missing)} 个，方式对不上的 {len(wrong)} 个（详见 docs/界面接口对照.md）"]
    lines += [f"  没有：{m} {p}" for m, p in missing]
    lines += [f"  方式对不上：{m} {p}（后端是 {b}）" for m, p, b in wrong]
    pytest.xfail("\n".join(lines))
