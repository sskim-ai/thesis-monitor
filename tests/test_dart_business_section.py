import asyncio
import json

import httpx
import pytest

from app.providers.dart_text_fallback import fetch_dart_document_text
from app.services.dart_public_financial_adapter import select_index_section


RECEIPT = "20260813000999"
CORP = "00001234"
CHAPTER = "II. 사업의 내용"


def index_html(*, corp=CORP, texts=("표지", "Ⅱ. 사업의 내용"), filing=RECEIPT, length="1234"):
    nodes = []
    for i, text in enumerate(texts, start=1):
        values = dict(text=text, rcpNo=filing, dcmNo="12345", eleId=str(i),
                      offset="123", length=length, tocNo=str(i), dtd="dart4.xsd")
        nodes.append(f"var node{i} = {{}};")
        nodes.extend(f"node{i}['{key}'] = {json.dumps(value, ensure_ascii=False)};"
                     for key, value in values.items())
    return (
        f'<span onclick="openCorpInfoNew(\'{corp}\', \'winCorpInfo\', \'/dsae001/selectPopup.ax\');"></span>'
        f'<button onclick="openPdfDownload(\'{RECEIPT}\', \'12345\');"></button>'
        f'<select><option value="rcpNo={RECEIPT}" selected>반기보고서</option></select>'
        "<script>" + "\n".join(nodes) + "</script>"
    )


def choose(html):
    return select_index_section(html, receipt_no=RECEIPT, corp_code=CORP, section_title=CHAPTER)


def test_approved_chapter_uses_only_exact_index_parameters():
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, text=index_html())
        return httpx.Response(200, text="<html><body>테스트 사업원문</body></html>")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await fetch_dart_document_text(client, RECEIPT, select_viewer=choose)

    result = asyncio.run(run())
    assert len(requests) == 2 and requests[1].url.path == "/report/viewer.do"
    assert dict(requests[1].url.params) == dict(
        rcpNo=RECEIPT, dcmNo="12345", eleId="2", offset="123", length="1234", tocNo="2", dtd="dart4.xsd",
    )
    assert result.text.strip() == "테스트 사업원문"


@pytest.mark.parametrize(("options", "reason"), [
    ({"corp": "00004321"}, "DART_ISSUER_FILING_BINDING_PENDING"),
    ({"filing": "20260813000998"}, "DART_REQUESTED_SECTION_NOT_UNIQUE"),
    ({"texts": (CHAPTER, CHAPTER)}, "DART_REQUESTED_SECTION_NOT_UNIQUE"),
    ({"length": "0"}, "DART_FILING_SECTION_LOCATOR_MISMATCH"),
])
def test_invalid_or_ambiguous_official_index_uses_no_second_request(options, reason):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, text=index_html(**options))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            await fetch_dart_document_text(client, RECEIPT, select_viewer=choose)

    with pytest.raises(ValueError, match=reason):
        asyncio.run(run())
    assert len(requests) == 1
