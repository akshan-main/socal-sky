"""Local application boundaries and operator actions, without real source data."""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from app_server import ReportApplication, create_server


class FakeService:
    def __init__(self):
        self.confirmed = None

    def status(self):
        return {"source":{"name":"test.xlsx"},"history":[]}

    def history(self):
        return [{"year":2026,"quarter":3,"status":"ready"}]

    def analyze(self, year, quarter):
        return {"status":"ready","period":{"year":year,"quarter":quarter}}

    def confirm_count(self, year, quarter, row, participants, reason, **kwargs):
        self.confirmed = (year,quarter,row,participants,reason,kwargs)
        return self.analyze(year,quarter)


class AppServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sky-http-test-")
        self.root = Path(self.temp.name)
        (self.root / "web").mkdir()
        (self.root / "web/index.html").write_text("<title>SKY Reports</title>")
        self.fake = FakeService()
        self.app = ReportApplication(self.root,self.root,service=self.fake,token="unit-test-token")
        self.server = create_server(self.app)
        self.thread = threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def request(self, method, path, data=None, *, authorized=True, extra=None):
        connection = http.client.HTTPConnection("127.0.0.1",self.port,timeout=5)
        headers = {"Content-Type":"application/json"}
        if authorized:
            headers["Authorization"] = "Bearer unit-test-token"
        headers.update(extra or {})
        body = None if data is None else json.dumps(data)
        connection.request(method,path,body=body,headers=headers)
        response = connection.getresponse()
        status, raw = response.status,response.read()
        connection.close()
        return status,json.loads(raw)

    def test_source_data_requires_private_session(self):
        status,_ = self.request("GET","/api/status",authorized=False)
        self.assertEqual(status,401)
        status,data = self.request("GET","/api/status")
        self.assertEqual(status,200)
        self.assertEqual(data["source"]["name"],"test.xlsx")

    def test_foreign_origin_and_rebound_host_are_rejected(self):
        status,_ = self.request("POST","/api/analyze",{"year":2026,"quarter":3},extra={"Origin":"https://unrelated.example"})
        self.assertEqual(status,403)
        status,_ = self.request("GET","/api/status",extra={"Host":"unrelated.example"})
        self.assertEqual(status,403)

    def test_count_confirmation_requires_reason_and_preserves_semantic_id(self):
        value = {"year":2026,"quarter":3,"row_number":34,"participants":3,"reason":"","expected_semantic_id":"row-v1"}
        status,_ = self.request("POST","/api/count",value)
        self.assertEqual(status,400)
        self.assertIsNone(self.fake.confirmed)
        value["reason"] = "Operator confirmed volunteers are excluded"
        status,_ = self.request("POST","/api/count",value)
        self.assertEqual(status,200)
        self.assertEqual(self.fake.confirmed[-1]["expected_semantic_id"],"row-v1")

    def test_arbitrary_files_cannot_be_registered_or_downloaded(self):
        with self.assertRaises(ValueError):
            self.app.register_file(self.root.parent / "not-owned.txt")
        status,_ = self.request("GET","/api/files/unknown")
        self.assertEqual(status,404)

    def test_bad_reporting_period_is_rejected_before_analyzing(self):
        status,_ = self.request("POST","/api/analyze",{"year":True,"quarter":3})
        self.assertEqual(status,400)


if __name__ == "__main__":
    unittest.main()
