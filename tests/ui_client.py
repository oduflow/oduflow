"""Browser-like test client, retaining port proofs from successful sign-ins."""

from starlette.testclient import TestClient


class SessionClient(TestClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.event_hooks["response"].append(self._remember_proof)

    def _remember_proof(self, response):
        proof = response.headers.get("X-Oduflow-Session")
        if proof:
            self.headers["X-Oduflow-Session"] = (
                self.headers.get("X-Oduflow-Session", "") + " " + proof
            ).strip()
