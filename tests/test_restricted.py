"""RMS Restricted companies: no bid page, no bids. Fakes only."""
import io
import json
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.modules.setdefault("boto3", types.SimpleNamespace(client=None))
os.environ.setdefault("IDENTITY_SECRET", "test-key")
import lambda_function as lf  # noqa: E402

LIST = {"companies": [{"id": 5, "name": "Bad & Co"}]}
DIR = {"pricing": {"5": {"name": "Bad & Co"}, "6": {"name": "Acme"}}}


class Restricted(unittest.TestCase):
    def run_it(self, qp=None, body=None, files=None):
        lf._RESTRICTED_CACHE.update(ts=0.0, ids=set(), names=set())
        files = files or {"restricted-issuers.json": LIST, "directory_companies.json": DIR}

        def get(Bucket, Key):
            return {"Body": io.BytesIO(json.dumps(files[Key]).encode())}
        s3 = types.SimpleNamespace(get_object=get)
        with mock.patch.object(lf, "boto3", types.SimpleNamespace(client=lambda *a, **k: s3)), \
                mock.patch.object(lf, "_send_bid_email") as send, mock.patch("builtins.print"):
            ev = {"queryStringParameters": qp or {}, "body": json.dumps(body) if body else None,
                  "requestContext": {"http": {"method": "POST" if body else "GET"}}}
            return lf.lambda_handler(ev, None), send

    def test_page(self):
        for qp in ({"bid": "5"}, {"name": "bad & co"}, {"company": "Bad & Co", "side": "sell"}):
            page = self.run_it(qp)[0]["body"]
            self.assertIn("Bad &amp; Co".lower() + " is restricted", page.lower())
            self.assertNotIn("<input", page)
        self.assertIn("<input", self.run_it({"bid": "6"})[0]["body"])

    def test_post(self):
        bid = {"submitter_name": "Al", "submitter_email": "al@x.com", "gross": 5, "min_size": 1, "max_size": 2,
               "structure": ["Fund"], "company_name": "X"}
        r, send = self.run_it(body=dict(bid, company_id="5"))
        self.assertEqual(r["statusCode"], 400)
        send.assert_not_called()
        r, send = self.run_it(body=dict(bid, company_id="6"))
        self.assertEqual(r["statusCode"], 200)
        send.assert_called_once()

    def test_unreadable_list_keeps_page_up(self):
        self.assertIn("<input", self.run_it({"bid": "5"}, files={"directory_companies.json": DIR})[0]["body"])


if __name__ == "__main__":
    unittest.main()
