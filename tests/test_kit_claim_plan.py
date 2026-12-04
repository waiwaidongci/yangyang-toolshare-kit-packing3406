"""配发计划与缺口计算的纯函数测试（不依赖数据库）。"""
import unittest

from service.domain import kit_claim as claims


def piece(piece_id, model, state="stock", held=None, ever_issued=0):
    return {"piece_id": piece_id, "model": model, "state": state,
            "held_by_order": held, "ever_issued": ever_issued}


class ShortageTests(unittest.TestCase):
    def test_issued_owned_pieces_offset_requirement(self):
        pieces = [piece("a1", "alpha", "issued", ever_issued=1)]
        self.assertEqual(claims.compute_shortage({"alpha": 2}, pieces),
                         {"alpha": 1})

    def test_pool_stock_covers_shortfall_before_calling_it_missing(self):
        pieces = [
            piece("a1", "alpha", "issued", ever_issued=1),
            piece("a2", "alpha", "stock", ever_issued=1),
        ]
        # 已领 1 + 余货 1，恰好配齐，无缺口。
        self.assertEqual(claims.compute_shortage({"alpha": 2}, pieces), {})

    def test_held_pieces_are_not_reusable_pool(self):
        pieces = [
            piece("a1", "alpha", "issued", ever_issued=1),
            piece("a2", "alpha", "stock", held="ord-1", ever_issued=1),
        ]
        # 余货被待签收单占用，不能再用于配齐。
        self.assertEqual(claims.compute_shortage({"alpha": 2}, pieces),
                         {"alpha": 1})

    def test_dropped_model_requirement_leaves_no_shortage(self):
        pieces = [piece("a1", "alpha", "issued", ever_issued=1)]
        self.assertEqual(claims.compute_shortage({"beta": 1}, pieces),
                         {"beta": 1})


class PlanTests(unittest.TestCase):
    def test_reused_returned_pieces_come_before_fresh_stock(self):
        pieces = [
            piece("fresh", "alpha", "stock", ever_issued=0),
            piece("used", "alpha", "stock", ever_issued=1),
        ]
        lines, shortage = claims.plan_allocation({"alpha": 1}, pieces)
        self.assertEqual(shortage, {})
        self.assertEqual(lines, [("alpha", "used", 1)])

    def test_plan_reuses_as_many_as_possible_then_takes_fresh(self):
        pieces = [
            piece("u1", "alpha", "stock", ever_issued=1),
            piece("f1", "alpha", "stock", ever_issued=0),
            piece("f2", "alpha", "stock", ever_issued=0),
        ]
        lines, shortage = claims.plan_allocation({"alpha": 3}, pieces)
        self.assertEqual(shortage, {})
        self.assertEqual([line[2] for line in lines], [1, 0, 0])
        self.assertEqual(sum(line[2] for line in lines), 1)

    def test_plan_reports_unfillable_shortage(self):
        pieces = [piece("f1", "alpha", "stock", ever_issued=0)]
        lines, shortage = claims.plan_allocation({"alpha": 3}, pieces)
        self.assertEqual(len(lines), 1)
        self.assertEqual(shortage, {"alpha": 2})

    def test_owned_issued_units_reduce_what_must_go_out(self):
        pieces = [
            piece("a1", "alpha", "issued", ever_issued=1),
            piece("f1", "alpha", "stock", ever_issued=0),
        ]
        lines, shortage = claims.plan_allocation({"alpha": 2}, pieces)
        self.assertEqual(shortage, {})
        self.assertEqual(lines, [("alpha", "f1", 0)])


if __name__ == "__main__":
    unittest.main()
