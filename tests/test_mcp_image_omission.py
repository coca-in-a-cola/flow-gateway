import json
import logging

from flow_gateway_independent.app import _image_response
from flow_gateway_independent.flow_driver import MAX_IMAGE_BYTES, FlowBrowserBackend
from tests.test_flow_driver_synthetic import FakeCdpLink, _AsyncReturn


def test_oversized_image_omission_is_in_attempt_and_response_diagnostics(tmp_path, caplog):
    image = b"RIFF" + b"\0" * 4 + b"WEBP" + b"x" * (MAX_IMAGE_BYTES + 1 - 12)
    backend = FlowBrowserBackend(
        cdp_link_factory=lambda: _AsyncReturn(FakeCdpLink(media_timeline=[[], ["private-id"]])),
        evidence_dir=tmp_path,
        timeout_s=2,
        byte_fetcher=lambda url: image,
    )
    evidence = backend.execute("private-key", {"kind": "flow_image", "prompt": "secret prompt"})
    assert evidence["status"] == "succeeded"
    with caplog.at_level(logging.WARNING):
        result = _image_response({"status": "succeeded", "idempotent_replay": False, "result": evidence})
    assert [block.type for block in result.content] == ["text"]
    text = result.content[0].text
    assert json.loads(text)["image_omitted"] == "size_limit_exceeded"
    assert all(value not in text for value in ("private-id", "private-key", "http", "secret prompt"))
    assert "MCP image omitted: size_limit_exceeded" in caplog.text
    attempt = json.loads(next((tmp_path / "diagnostics").glob("attempt-*.json")).read_text())
    assert attempt["image_response_omitted"] == "size_limit_exceeded"
