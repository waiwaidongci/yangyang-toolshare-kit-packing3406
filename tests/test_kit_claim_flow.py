"""分批领用 / 改型续领 / 补领单快照 / 退回腾库的端到端规则测试。"""
from service.domain import kit_claim as claims

from .claim_support import AUDIENCE, ACTIVITY, T0, ClaimDatabaseCase


class BatchClaimTests(ClaimDatabaseCase):
    def test_kit_can_be_claimed_in_batches(self):
        # 首批只有 1 件可领：先按当前可配量建单签收，余货补齐后再领第二批。
        self.open_activity({"alpha": 2})
        self.add("a1", "alpha")
        first = self.order("ord-1", T0 + 2)
        self.assertEqual(first["issued_units"], 1)
        self.sign("ord-1", T0 + 3)
        # 第二批：再入库一件后继续领，已领的 1 件冲抵需求，只补 1 件。
        self.add("a2", "alpha", at=T0 + 4)
        second = self.order("ord-2", T0 + 5)
        self.assertEqual(second["issued_units"], 1)
        self.sign("ord-2", T0 + 6)
        status = self.status(T0 + 7)
        self.assertEqual(status["issued"], {"alpha": 2})
        self.assertEqual(status["shortage"], {})

    def test_requirement_model_change_keeps_claiming_with_new_mix(self):
        self.open_activity({"alpha": 1})
        self.add("a1", "alpha")
        self.order("ord-1", T0 + 2)
        self.sign("ord-1", T0 + 3)
        # 活动改型号：alpha 已领仍算已领，新增 beta 需求。
        self.revise({"alpha": 1, "beta": 1}, T0 + 4)
        self.add("b1", "beta", at=T0 + 5)
        second = self.order("ord-2", T0 + 6)
        self.sign("ord-2", T0 + 7)
        status = self.status(T0 + 8)
        self.assertEqual(status["need_revision"], 2)
        self.assertEqual(status["issued"], {"alpha": 1, "beta": 1})
        self.assertEqual(status["shortage"], {})

    def test_returned_surplus_is_reused_so_one_fewer_new_piece_goes_out(self):
        self.open_activity({"alpha": 1})
        self.add("a1", "alpha")
        self.order("ord-1", T0 + 2)
        self.sign("ord-1", T0 + 3)
        # a1 退回，成为套内余货；同时补一件从未出库的新货。
        self.return_piece("a1", T0 + 4)
        self.add("a2", "alpha", at=T0 + 5)
        order = self.order("ord-2", T0 + 6)
        # 只缺 1 件，且应优先复用退回余货 a1，而不是新货 a2。
        self.assertEqual(order["issued_units"], 1)
        self.assertEqual(order["reused_units"], 1)
        self.assertEqual(order["lines"][0]["piece_id"], "a1")
        self.assertTrue(order["lines"][0]["reused"])

    def test_signed_receipt_reads_back_its_own_snapshot_after_model_change(self):
        self.open_activity({"alpha": 1})
        self.add("a1", "alpha")
        self.order("ord-1", T0 + 2)
        signed = self.sign("ord-1", T0 + 3)
        self.revise({"beta": 1}, T0 + 4)
        receipt = self.call("read-replenish-order", {
            "activity_id": ACTIVITY, "audience": AUDIENCE,
            "order_id": "ord-1", "as_of": T0 + 5,
        })
        # 回读仍是当时配法：alpha / a1，且为已签收快照。
        self.assertEqual(receipt["state"], "signed")
        self.assertEqual(receipt["need_revision"], 1)
        self.assertEqual(receipt["lines"], signed["lines"])
        self.assertEqual(receipt["lines"][0]["model"], "alpha")

    def test_concurrent_change_old_order_still_fillable_and_no_overissue_signs(self):
        # 需求 alpha=1；建单后、签收前改需求为 alpha=2（只会更缺，不会多发）。
        self.open_activity({"alpha": 1})
        self.add("a1", "alpha")
        self.order("ord-1", T0 + 2)
        self.revise({"alpha": 2}, T0 + 3)
        # 旧单仍配得齐（a1 在库且归本单）且不会多发，照单签收。
        signed = self.sign("ord-1", T0 + 4)
        self.assertEqual(signed["state"], "signed")
        status = self.status(T0 + 5)
        self.assertEqual(status["issued"], {"alpha": 1})
        self.assertEqual(status["shortage"], {"alpha": 1})

    def test_concurrent_change_that_would_overissue_deactivates_old_order(self):
        # 需求 alpha=2；建单配发 2 件，签收前需求改成 alpha=1，旧单照发会多发 1 件。
        self.open_activity({"alpha": 2})
        self.add("a1", "alpha")
        self.add("a2", "alpha")
        self.order("ord-1", T0 + 2)
        self.revise({"alpha": 1}, T0 + 3)
        self.rejected("sign-replenish-order", {
            "activity_id": ACTIVITY, "audience": AUDIENCE,
            "order_id": "ord-1", "as_of": T0 + 4,
        }, "order_deactivated")
        receipt = self.call("read-replenish-order", {
            "activity_id": ACTIVITY, "audience": AUDIENCE,
            "order_id": "ord-1", "as_of": T0 + 5,
        })
        self.assertEqual(receipt["state"], "deactivated")
        # 停用后占用释放，两件都回到可配发池。
        status = self.status(T0 + 6)
        self.assertEqual(status["pool"], {"alpha": 2})
        self.assertEqual(status["issued"], {})

    def test_first_signed_wins_when_two_orders_contend_for_one_piece(self):
        self.open_activity({"alpha": 1})
        self.add("a1", "alpha")
        # 第一张单建单即占用 a1。
        self.order("ord-1", T0 + 2)
        # 第二张单无库存可配，建不出来，不会重复出库同一件。
        self.rejected("create-replenish-order", {
            "activity_id": ACTIVITY, "audience": AUDIENCE,
            "order_id": "ord-2", "as_of": T0 + 3,
        }, "insufficient_stock")
        self.sign("ord-1", T0 + 4)
        status = self.status(T0 + 5)
        self.assertEqual(status["issued"], {"alpha": 1})

    def test_retrying_sign_does_not_double_issue(self):
        self.open_activity({"alpha": 1})
        self.add("a1", "alpha")
        self.order("ord-1", T0 + 2)
        first = self.sign("ord-1", T0 + 3)
        retry = self.sign("ord-1", T0 + 4)
        self.assertEqual(first, retry)
        status = self.status(T0 + 5)
        self.assertEqual(status["issued"], {"alpha": 1})
        # 应用层幂等键重放：同一请求键返回同一结果，不产生第二次出库。
        payload = {"activity_id": ACTIVITY, "audience": AUDIENCE,
                   "order_id": "ord-1", "as_of": T0 + 6}
        replayed = self.call("sign-replenish-order", payload, request_key="key-sign")
        replayed2 = self.call("sign-replenish-order", payload, request_key="key-sign")
        self.assertEqual(replayed, replayed2)
        self.assertEqual(self.status(T0 + 7)["issued"], {"alpha": 1})

    def test_kit_releases_only_after_last_piece_returns(self):
        self.open_activity({"alpha": 2}, kit_quantity=1)
        self.add("a1", "alpha")
        self.add("a2", "alpha")
        self.order("ord-1", T0 + 2)
        self.sign("ord-1", T0 + 3)
        # 活动结束。
        self.revise(None, T0 + 4, status="closed")
        first = self.return_piece("a1", T0 + 5)
        self.assertFalse(first["kit_released"])
        self.assertEqual(self.status(T0 + 6)["kits_released"], 0)
        last = self.return_piece("a2", T0 + 7)
        self.assertTrue(last["kit_released"])
        self.assertEqual(self.status(T0 + 8)["kits_released"], 1)
        self.assertEqual(self.status(T0 + 8)["pool"], {"alpha": 2})

    def test_closed_activity_cannot_create_new_order(self):
        self.open_activity({"alpha": 1})
        self.add("a1", "alpha")
        self.revise(None, T0 + 2, status="closed")
        self.rejected("create-replenish-order", {
            "activity_id": ACTIVITY, "audience": AUDIENCE,
            "order_id": "ord-1", "as_of": T0 + 3,
        }, "activity_closed")

    def test_cannot_create_order_when_requirements_already_covered(self):
        self.open_activity({"alpha": 1})
        self.add("a1", "alpha")
        self.order("ord-1", T0 + 2)
        self.sign("ord-1", T0 + 3)
        self.rejected("create-replenish-order", {
            "activity_id": ACTIVITY, "audience": AUDIENCE,
            "order_id": "ord-2", "as_of": T0 + 4,
        }, "nothing_to_issue")

    def test_deactivated_order_cannot_be_signed_later(self):
        self.open_activity({"alpha": 2})
        self.add("a1", "alpha")
        self.add("a2", "alpha")
        self.order("ord-1", T0 + 2)
        self.revise({"alpha": 1}, T0 + 3)
        self.rejected("sign-replenish-order", {
            "activity_id": ACTIVITY, "audience": AUDIENCE,
            "order_id": "ord-1", "as_of": T0 + 4,
        }, "order_deactivated")
        # 即便需求再改回去，停用单也不可复活。
        self.revise({"alpha": 2}, T0 + 5)
        self.rejected("sign-replenish-order", {
            "activity_id": ACTIVITY, "audience": AUDIENCE,
            "order_id": "ord-1", "as_of": T0 + 6,
        }, "order_deactivated")

    def test_audience_isolation(self):
        self.open_activity({"alpha": 1})
        self.rejected("claim-activity-status", {
            "activity_id": ACTIVITY, "audience": "other", "as_of": T0,
        }, "unknown_activity", 404)

    def test_stock_pieces_show_in_pool_and_shortage_reflects_gap(self):
        self.open_activity({"alpha": 2, "beta": 1})
        self.add("a1", "alpha")
        status = self.status(T0 + 2)
        self.assertEqual(status["pool"], {"alpha": 1})
        self.assertEqual(status["shortage"], {"alpha": 1, "beta": 1})
