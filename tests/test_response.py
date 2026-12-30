import base64
import hashlib
import json
from types import SimpleNamespace
import pytest
from libersh.response import (
    MAX_MCP_RESPONSE_BYTES, encode_bytes, fit_page_payload, format_result,
    framed_size, page_payload,
)
from libersh.files import decode_payload, read_sftp_page


def test_binary_and_utf8():
    binary = bytes([0, 255, 254]) + b"Hello"
    info = encode_bytes(binary)
    assert info["encoding"] == "base64"
    assert base64.b64decode(info["data"]) == binary
    assert decode_payload(info["data"], "base64") == binary
    assert encode_bytes("文字".encode())["encoding"] == "utf-8"
    assert page_payload(b"abc", 1, 8)["next_offset"] == 4
    with pytest.raises(ValueError):
        decode_payload("!", "base64")


def test_bounded_response():
    assert json.loads(format_result({"x": "hello"}))["x"] == "hello"
    assert framed_size({"x": "hello"}) < MAX_MCP_RESPONSE_BYTES
    with pytest.raises(ValueError):
        format_result({"x": "\\x00" * 800_000})


def test_page_auto_shrinks_to_final_envelope():
    source = bytes(800_000)
    first = fit_page_payload(source, 0, len(source), len(source), {"path": "/stdout"})
    assert first["size_limit_adjusted"]
    assert first["size_limit_reason"] == "mcp_response_budget"
    assert first["encoding"] == "utf-8"
    assert 0 < first["mcp_response_bytes"] < MAX_MCP_RESPONSE_BYTES
    assert first["mcp_response_bytes"] == framed_size(first)
    assert first["next_offset"] == first["returned_bytes"]
    second = fit_page_payload(
        source[first["next_offset"]:], first["next_offset"], len(source),
        len(source) - first["next_offset"], {"path": "/stdout"},
    )
    assert not second["has_more"]
    assert (first["data"] + second["data"]).encode() == source
    assert second["mcp_response_bytes"] == framed_size(second)


def test_binary_page_and_utf8_boundaries():
    binary = bytes([255]) * (2 * 1024 * 1024)
    page = fit_page_payload(binary, 0, len(binary), len(binary), {"path": "/binary"})
    assert page["encoding"] == "base64"
    assert not page["size_limit_adjusted"]
    assert base64.b64decode(page["data"]) == binary
    assert framed_size(page) < MAX_MCP_RESPONSE_BYTES
    utf8 = "猫猫猫".encode("utf-8")
    first = fit_page_payload(utf8[:8], 0, len(utf8), 8, {"path": "/utf8"})
    assert first["encoding"] == "utf-8"
    assert first["returned_bytes"] == 6
    assert first["size_limit_reason"] == "utf8_boundary"
    second = fit_page_payload(utf8[6:], 6, len(utf8), 8, {"path": "/utf8"})
    assert first["data"] + second["data"] == "猫猫猫"


def test_page_budget_includes_job_metadata():
    source = bytes(800_000)
    metadata = {"path": "/var/tmp/log", "job_id": "f" * 32, "stream": "stdout"}
    page = fit_page_payload(source, 0, len(source), len(source), metadata)
    assert page["job_id"] == metadata["job_id"]
    assert page["stream"] == "stdout"
    assert page["mcp_response_bytes"] == framed_size(page)
    assert page["mcp_response_bytes"] < MAX_MCP_RESPONSE_BYTES


def test_forced_base64_preserves_byte_boundaries():
    source = "猫猫".encode("utf-8")
    first = fit_page_payload(source[:2], 0, len(source), 2, encoding="base64")
    assert first["encoding"] == "base64"
    assert not first["size_limit_adjusted"]
    assert first["next_offset"] == 2
    assert base64.b64decode(first["data"]) == source[:2]
    tail = fit_page_payload(source[2:], 2, len(source), 4, encoding="base64")
    assert tail["encoding"] == "base64"
    assert not tail["has_more"]
    assert base64.b64decode(tail["data"]) == source[2:]
    empty = fit_page_payload(b"", len(source), len(source), 2, encoding="base64")
    assert empty["encoding"] == "base64" and empty["data"] == ""
    with pytest.raises(ValueError, match="encoding"):
        fit_page_payload(b"a", 0, 1, 1, encoding="bad")


def test_decode_payload_verifies_chunk_sha256():
    source = b"\x00\xff\x01"
    encoded = base64.b64encode(source).decode()
    digest = hashlib.sha256(source).hexdigest()
    assert decode_payload(encoded, "base64", expected_sha256=digest.upper()) == source
    with pytest.raises(ValueError, match="mismatch"):
        decode_payload(encoded, "base64", expected_sha256="0" * 64)
    with pytest.raises(ValueError, match="64-digit"):
        decode_payload(encoded, "base64", expected_sha256="short")


@pytest.mark.asyncio
async def test_sftp_page_respects_stat_size_and_rejects_unexpected_eof():
    class GrowingFile:
        def __init__(self, contents):
            self.contents = contents
            self.offset = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def seek(self, offset):
            self.offset = offset

        async def read(self, size):
            result = self.contents[self.offset:self.offset + size]
            self.offset += len(result)
            return result

    class ChangingSftp:
        def __init__(self, contents):
            self.contents = contents

        async def stat(self, path):
            return SimpleNamespace(size=3)

        def open(self, *_, **__):
            return GrowingFile(self.contents)

    page = await read_sftp_page(ChangingSftp(b"abcdef"), "/fake", limit=5, encoding="base64")
    assert page["total_bytes"] == page["next_offset"] == 3
    assert base64.b64decode(page["data"]) == b"abc"
    with pytest.raises(ValueError, match="stable source"):
        await read_sftp_page(ChangingSftp(b"ab"), "/fake", limit=5, encoding="base64")
