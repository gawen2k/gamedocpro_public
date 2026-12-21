"""Actual bounded binary source transport, scope and current/late authority."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from document_files import document_relative
from gdp.api import create_app
from gdp.document_import_service import DocumentImportService
from gdp.document_import_targets import targets
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from test_history_api import original_files, private_files
from test_project_api import project_api as project_api
from test_workspace_api import workspace_api as workspace_api

pytestmark=pytest.mark.integration



def upload(api,raw=b"# heading\r\nordinary MD\nlast",**extra):
    response=api.client.post(api.path("document-imports/sources"),content=raw,headers={**api.headers("source-key-000000000"),
        "Content-Type":"application/octet-stream","X-GDP-Request-ID":"req_source",**extra})
    assert response.status_code==200,response.text
    return response.json()


def prepare(api,source,**fields):
    response=api.post("document-imports",{"request_id":"req_prepare","source_id":source["id"],"expected_source_sha256":source["sha256"],
        "mode":"new","title":"MD 가져오기","module":"imported","status":"draft",**fields},key="prepare-key-000000000")
    assert response.status_code==200,response.text
    return response.json()


def test_source_preserved_before_parse_errors_download_after_discard(workspace_api):
    api=workspace_api
    raw=b"# broken UTF8\n\xff"
    source=upload(api,raw)
    assert source["preview"]["errors"][0]["code"]=="invalid_utf8"
    assert api.client.get(api.path("document-imports/sources?request_id=req_source"),headers=api.headers()).json()==source
    view=prepare(api,source)
    assert view["status"]=="invalid"
    assert api.post("document-imports/"+view["id"]+"/discard",{"request_id":"req_discard","expected_preview_digest":view["preview_digest"]}).status_code==200
    response=api.client.get(api.path("document-imports/sources/"+source["id"]+"/content"),headers=api.headers())
    assert response.content==raw and response.headers["content-type"]=="application/octet-stream"
    assert response.headers["content-disposition"]=='attachment; filename="parkd-document-import-source.md"'
    assert response.headers["x-gdp-source-sha256"]==hashlib.sha256(raw).hexdigest()
    assert response.headers["x-gdp-source-id"]==source["id"] and response.headers["x-gdp-project-id"]==api.project_id
    assert response.headers["x-content-type-options"]=="nosniff"
    assert int(response.headers["content-length"])==len(raw)


def test_real_http_new_apply_export_bytes_and_request_replay(workspace_api):
    api=workspace_api
    source=upload(api)
    view=prepare(api,source)
    assert view["status"]=="ready"
    assert api.client.get(api.path("document-imports?request_id=req_prepare"),headers=api.headers()).json()==view
    decision={"request_id":"req_apply","expected_preview_digest":view["preview_digest"]}
    result=api.post("document-imports/"+view["id"]+"/apply",decision,key="apply-key-000000000")
    assert result.status_code==200,result.text
    assert result.json()["receipt"]["saved"] and not result.json()["receipt"]["committed"]
    changes=api.client.get(api.path("git/changes"),headers=api.headers()).json()
    assert [item["path"] for item in changes["files"]]==[document_relative(api.repo,view["document_id"])]
    exported=api.client.get(api.path("documents/"+view["document_id"]+"/export"),headers=api.headers())
    assert exported.status_code==200 and exported.content.endswith(b"# heading\r\nordinary MD\nlast")
    assert hashlib.sha256(exported.content).hexdigest()==view["preview"]["after"]["sha256"]
    assert api.post("document-imports/"+view["id"]+"/apply",decision,key="apply-key-000000000").json()["receipt"]==result.json()["receipt"]
    assert api.post("document-imports/"+view["id"]+"/apply",{**decision,"source_base64":"evil"}).status_code==422


@pytest.mark.parametrize("suffix",["document-imports?request_id=req_missing","document-imports/sources?request_id=req_missing","document-imports/targets"])
def test_cold_reads_and_shutdown_have_no_journal_or_pending_publication(workspace_api,suffix):
    api=workspace_api
    _,state=ProjectStore(api.settings).workspace_paths(api.project_id)
    before,originals=private_files(state),original_files(api.repo)
    with patch("gdp.storage.WorkspaceStorage._load",side_effect=AssertionError("init")),patch("gdp.storage.WorkspaceStorage.commit_selected",side_effect=AssertionError("commit")), \
            patch("gdp.storage.WorkspaceStorage._recover",side_effect=AssertionError("recover")),patch("gdp.workspace_api.WorkspaceHub.schedule",side_effect=AssertionError("schedule")):
        with TestClient(create_app(project_settings=api.settings),base_url="http://127.0.0.1:8765") as client:
            token=client.get("/api/v1/local-session").json()["token"]
            response=client.get(api.path(suffix),headers={"X-GDP-Session":token})
            assert response.status_code==(200 if suffix.endswith("targets") else 404),response.text
    assert private_files(state)==before and original_files(api.repo)==originals


@pytest.mark.parametrize("query",["kind=md","storage=local","path=/etc/passwd"])
def test_upload_closed_queries_are_rejected_before_body_iteration(workspace_api,query):
    from starlette.requests import Request
    async def unread(self):
        raise AssertionError("body read")
        yield b""
    with patch.object(Request,"stream",unread):
        response=workspace_api.client.post(workspace_api.path("document-imports/sources?"+query),content=b"# raw",headers={
            **workspace_api.headers(),"Content-Type":"application/octet-stream","X-GDP-Request-ID":"req_source"})
    assert response.status_code==422


@pytest.mark.parametrize("size",[600*1024,3*1024*1024])
def test_normal_large_raw_source_crosses_old_middleware_limits_without_mutation(workspace_api,size):
    api=workspace_api
    raw=b"# long\n"+b"x"*size
    before=original_files(api.repo)
    source=upload(api,raw)
    assert source["size_bytes"]==len(raw) and source["preview"]["excerpt_truncated"]
    assert source["preview"]["error_count"]==0 and original_files(api.repo)==before


@pytest.mark.parametrize("declared,expected",[(str(8*1024*1024+1),413),("invalid",413),("2",422)])
def test_declared_length_is_bounded_and_must_equal_actual_stream(workspace_api,declared,expected):
    from gdp.document_import_source import DocumentImportSourceStore
    with patch.object(DocumentImportSourceStore,"save",side_effect=AssertionError("must not preserve incomplete bytes")):
        response=workspace_api.client.post(workspace_api.path("document-imports/sources"),content=b"# raw",headers={
            **workspace_api.headers(),"Content-Type":"application/octet-stream","Content-Length":declared,"X-GDP-Request-ID":"req_source"})
    assert response.status_code==expected


def test_chunked_actual_bytes_limit_is_enforced_without_length(workspace_api):
    from gdp.document_import_source import DocumentImportSourceStore
    def chunks():
        for _ in range(8):yield b"x"*(1024*1024)
        yield b"x"
    with patch.object(DocumentImportSourceStore,"save",side_effect=AssertionError("oversize")):
        response=workspace_api.client.post(workspace_api.path("document-imports/sources"),content=chunks(),headers={
            **workspace_api.headers(),"Content-Type":"application/octet-stream","X-GDP-Request-ID":"req_source"})
    assert response.status_code==413


@pytest.mark.parametrize("suffix,size",[("document-imports/sources/extra",16385),("unrelated",16385),("ids",2*1024*1024+1),("document-imports",16*1024*1024+1)])
def test_exact_route_transport_does_not_expand_other_path_limits(workspace_api,suffix,size):
    response=workspace_api.client.post(workspace_api.path(suffix),content=b"x"*size,headers={**workspace_api.headers(),"Content-Type":"application/json"})
    assert response.status_code==413


@pytest.mark.parametrize("private_error",[False,True])
def test_local_late_authority_overrides_source_preview_and_private_error(workspace_api,private_error):
    import gdp.document_import_api as module
    api=workspace_api
    source=upload(api)
    actual=module.source_preview
    paths=ProjectStore.workspace_paths
    denied=False
    def observed(*args,**kwargs):
        nonlocal denied
        value=actual(*args,**kwargs)
        denied=True
        if private_error:raise ProjectError("private",str(api.repo),422)
        return value
    def current(self,*args,**kwargs):
        if denied:raise ProjectError("project_missing","missing",404)
        return paths(self,*args,**kwargs)
    with patch.object(module,"source_preview",observed),patch.object(ProjectStore,"workspace_paths",current):
        response=api.client.get(api.path("document-imports/sources/"+source["id"]),headers=api.headers())
    assert response.status_code==404 and str(api.repo) not in response.text
