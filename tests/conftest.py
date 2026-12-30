import json

import httpx
import pytest

from sdcmodeler.client import SDCStudioClient

BASE = "https://sdcstudio.test.local"
KEY = "sdcs_" + "a" * 48
BUILD_KEY = "sdcstudio_build_" + "c" * 48
RUN_KEY = "sdcstudio_run_" + "d" * 48


class Fake:
    """A scripted SDCStudio: routes keyed by (method, path) -> (status, body or callable)."""

    def __init__(self):
        self.routes: dict = {}
        self.calls: list = []
        # assemble() checks the Modeler's default project once; most tests have one.
        self.on("GET", "/api/v1/auth/modeler/", body={"project_ct_id": "p-default", "projects": []})

    def on(self, method, path, status=200, body=None, headers=None):
        self.routes[(method, path)] = (status, body, headers or {})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        key = (request.method, request.url.path)
        if request.url.host != "sdcstudio.test.local":
            key = (request.method, str(request.url))
        if key not in self.routes:
            return httpx.Response(404, json={"error": f"no route {key}"})
        status, body, headers = self.routes[key]
        if callable(body):
            body = body(request)
        if isinstance(body, (bytes, bytearray)):
            return httpx.Response(status, content=body, headers=headers)
        return httpx.Response(status, json=body, headers=headers)

    def client(self, api_key=KEY, **kwargs) -> SDCStudioClient:
        http = httpx.Client(transport=httpx.MockTransport(self.handler), base_url=BASE)
        return SDCStudioClient(base_url=BASE, api_key=api_key, http=http, **kwargs)


@pytest.fixture
def fake():
    return Fake()


def body_of(request: httpx.Request):
    return json.loads(request.content) if request.content else {}


#: The tools that publish into a project the person confirmed (remote MCP PRD 3.19), and the default project
#: the fake SDCStudio names.
CONFIRMS_PROJECT = ("build_model", "build_and_deliver", "translate_model")
DEFAULT_PROJECT = "p-default"


def confirmed(name, arguments):
    """The call as an assistant sends it once the person confirmed the project: the default one, unless the call
    names a project, or sends ``project`` as None to leave it out."""
    if name not in CONFIRMS_PROJECT or not isinstance(arguments, dict):
        return arguments
    if "project" in arguments:
        return {k: v for k, v in arguments.items() if not (k == "project" and v is None)}
    return {**arguments, "project": DEFAULT_PROJECT}
