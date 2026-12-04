"""分批领用流程的临时数据库测试支撑。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import kit_claim_workflow
from service.errors import ServiceError

AUDIENCE = "station-a"
ACTIVITY = "camp"
T0 = 1_700_000_000  # 2023-11-14，满足 instant 的最小纪元秒限制


class ClaimDatabaseCase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        path = Path(self.directory.name) / "claims.sqlite3"
        self.app = Application(path, kit_claim_workflow.configure,
                               kit_claim_workflow.ACTIONS,
                               kit_claim_workflow.REPLAY_ACTIONS)

    def call(self, action, data, request_key=None):
        return self.app.dispatch(action, data, request_key)[0]

    def rejected(self, action, data, code, status=409):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, data)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(caught.exception.status, status)

    # -- 常用构造 ---------------------------------------------------------- #
    def open_activity(self, required, kit_quantity=1, activity_id=ACTIVITY, at=T0):
        return self.call("open-claim-activity", {
            "activity_id": activity_id, "audience": AUDIENCE,
            "kit_quantity": kit_quantity, "as_of": at, "required": required,
        })

    def add(self, piece_id, model, kit_seq=1, at=T0 + 1, activity_id=ACTIVITY):
        return self.call("add-claim-piece", {
            "activity_id": activity_id, "audience": AUDIENCE, "piece_id": piece_id,
            "model": model, "kit_seq": kit_seq, "as_of": at,
        })

    def order(self, order_id, at, activity_id=ACTIVITY):
        return self.call("create-replenish-order", {
            "activity_id": activity_id, "audience": AUDIENCE,
            "order_id": order_id, "as_of": at,
        })

    def sign(self, order_id, at, activity_id=ACTIVITY):
        return self.call("sign-replenish-order", {
            "activity_id": activity_id, "audience": AUDIENCE,
            "order_id": order_id, "as_of": at,
        })

    def return_piece(self, piece_id, at, kit_seq=1, activity_id=ACTIVITY):
        return self.call("return-claim-piece", {
            "activity_id": activity_id, "audience": AUDIENCE,
            "piece_id": piece_id, "kit_seq": kit_seq, "as_of": at,
        })

    def status(self, at, activity_id=ACTIVITY):
        return self.call("claim-activity-status", {
            "activity_id": activity_id, "audience": AUDIENCE, "as_of": at,
        })

    def revise(self, required, at, status=None, activity_id=ACTIVITY):
        data = {"activity_id": activity_id, "audience": AUDIENCE, "as_of": at}
        if required is not None:
            data["required"] = required
        if status is not None:
            data["status"] = status
        return self.call("revise-claim-requirements", data)
