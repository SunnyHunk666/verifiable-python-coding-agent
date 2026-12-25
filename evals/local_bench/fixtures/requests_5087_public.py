"""Public behavior probes for Requests #5087, copied into an isolated checkout by the replay."""
import json
from types import SimpleNamespace

import pytest
from requests import Response
from urllib3.exceptions import ProtocolError


def response_with(body):
    response = Response()
    response.status_code = 200
    response.raw = SimpleNamespace(stream=lambda *args, **kwargs: body)
    return response


def test_repeat_after_interrupted_read():
    def body():
        yield b"first chunk"
        raise ProtocolError("interrupted body")

    response = response_with(body())
    observations = []
    for _ in range(2):
        try:
            observations.append(response.content)
        except Exception as exc:
            observations.append(exc)

    first, second = observations
    # Record identity as a measurement; the public acceptance assertions below only require errors.
    print("REPLAY_OBSERVATION=" + json.dumps({
        "reads": [{"type": type(obj).__name__, "value": str(obj)} for obj in observations],
        "same_object": first is second,
    }))
    assert isinstance(first, Exception)
    assert isinstance(second, Exception)


@pytest.mark.parametrize("chunks", [(), (b"one", b"two")], ids=["empty", "nonempty"])
def test_successful_content_remains_readable(chunks):
    response = response_with(iter(chunks))
    assert response.content == b"".join(chunks)
    assert response.content == b"".join(chunks)
