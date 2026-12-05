"""Create a labeled synthetic workspace through the real, authenticated API."""

from getpass import getpass
from http.client import HTTPConnection, HTTPException
from http.cookies import SimpleCookie
import json
from uuid import uuid4

from backend.app.native import HOST, FoundationError
from backend.app.workflow_values import CONTRACT, DESTINATION_TEMPLATE, SECRET_REF


def seed_workspace(port):
    try:
        email = input("Registered local owner email: ").strip()
        editor = input("Registered editor email: ").strip()
        password = getpass("Owner password: ")
    except (EOFError, KeyboardInterrupt):
        raise FoundationError("SEED_INPUT_REQUIRED: use an interactive terminal and two registered users") from None
    if not email or not editor or email.lower() == editor.lower():
        raise FoundationError("SEED_INPUT_REQUIRED: supply two different registered users")

    cookies = SimpleCookie()
    csrf = None

    def call(method, path, data=None):
        connection = HTTPConnection(HOST, port, timeout=8)
        try:
            headers = {"Origin": f"http://{HOST}:{port}", "Cookie": "; ".join(
                f"{name}={cookie.value}" for name, cookie in cookies.items()
            )}
            if data is not None:
                headers.update({"Content-Type": "application/json", "X-CSRF-Token": csrf, "Idempotency-Key": uuid4().hex})
            connection.request(method, "/api/v1" + path, None if data is None else json.dumps(data), headers)
            with connection.getresponse() as response:
                if not 200 <= response.status < 300:
                    raise FoundationError(f"SEED_HTTP_ERROR: {method} {path} returned HTTP {response.status}")
                for name, value in response.getheaders():
                    if name.lower() == "set-cookie":
                        cookies.load(value)
                return json.loads(response.read(32_769))
        except (OSError, HTTPException, ValueError):
            raise FoundationError("SEED_API_UNAVAILABLE: start the API with project serve") from None
        finally:
            connection.close()

    csrf = call("GET", "/auth/csrf")["csrf_token"]
    call("POST", "/auth/login", {"email": email, "password": password})
    del password
    csrf = call("GET", "/auth/csrf")["csrf_token"]
    tenant = call("POST", "/tenants", {"name": "Synthetic inventory demo " + uuid4().hex[:8]})["id"]
    print(f"Created synthetic workspace {tenant}.", flush=True)
    prefix = f"/tenants/{tenant}"
    call("POST", prefix + "/memberships", {"email": editor, "role": "editor"})
    call("POST", prefix + "/inventory", {"sku": "DEMO-STOCK", "name": "Synthetic stock", "initial_units": 25})
    destination = call("POST", prefix + "/destinations", {
        "name": "Local inventory receiver", "endpoint_url": DESTINATION_TEMPLATE, "secret_ref": SECRET_REF,
    })
    workflow = call("POST", prefix + "/workflows", {
        "name": "Inventory adjustment", "definition": {
            "contract_version": CONTRACT, "destination_id": destination["id"], "two_person_approval": True,
            "maximum_absolute_delta": 10, "minimum_reason_length": 10,
        },
    })
    call("POST", prefix + f"/workflows/{workflow['id']}/publish", {"expected_revision": workflow["draft_revision"]})
    print("The synthetic item and published workflow are ready. The editor submits and the owner decides in the browser.")
    return 0
