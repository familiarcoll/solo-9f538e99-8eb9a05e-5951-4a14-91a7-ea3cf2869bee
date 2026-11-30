"""规划器测试：合并规则、短读段被长读段包的完整覆盖、双限额选案、无解原因。"""
import unittest

from rtu_lab.planner import READ_TX, plan_batch, validate_requests, _solve_side


def rows(*pairs):
    return [{"start": s, "qty": q} for s, q in pairs]


class PlannerTests(unittest.TestCase):
    def test_validation_limits(self):
        ok, err = validate_requests(rows((0, 16)))
        self.assertIsNone(err)
        _, err = validate_requests(rows((0, 17)))
        self.assertIn("数量", err)
        _, err = validate_requests(rows((60, 8)))
        self.assertIn("超出读数区", err)
        _, err = validate_requests([{"start": "x", "qty": 1}])
        self.assertIn("不是整数", err)
        _, err = validate_requests([{"start": 0, "qty": 1}] * 13)
        self.assertIn("最多 12", err)

    def test_partition_options_by_frame_count(self):
        # 三条可并入一帧的请求：保留每个帧数下的最优方案（1/2/3 帧都存在）
        reqs, _ = validate_requests(rows((0, 2), (1, 2), (3, 2)))
        options = _solve_side(reqs)
        self.assertEqual(sorted(options), [1, 2, 3])
        one_frame = options[1][1]
        self.assertEqual(len(one_frame), 1)
        self.assertEqual(one_frame[0].covers, [0, 1, 2])

    def test_nested_short_request_fully_covered(self):
        # (0,10) 包住 (2,2)：合帧必须读 0..9，短请求从帧内完整切出 2 个值
        p = plan_batch(rows((0, 10), (2, 2), (30, 2)), 3, False, 10, 1000)
        self.assertTrue(p["feasible"])
        self.assertEqual(p["request_frame_count"], 2)
        merged = p["frames"][0]
        self.assertEqual((merged["start"], merged["qty"]), (0, 10))
        self.assertEqual(merged["covers"], [0, 1])

    def test_nested_short_inside_long_after_clear(self):
        # 清零前的长读段包住短读段，清零后还有一条；帧不得跨清零且必须全覆盖
        p = plan_batch(rows((0, 16), (3, 2), (7, 3)), 3, True, 10, 1000)
        self.assertTrue(p["feasible"])
        self.assertEqual([f["kind"] for f in p["frames"]], ["read", "clear"])
        read = p["frames"][0]
        self.assertEqual((read["start"], read["qty"]), (0, 16))
        self.assertEqual(read["covers"], [0, 1, 2])
        for index, (start, qty) in enumerate([(0, 16), (3, 2), (7, 3)]):
            self.assertIn(index, read["covers"])
            self.assertLessEqual(read["start"], start)
            self.assertLessEqual(start + qty, read["start"] + read["qty"])

    def test_span_limit_splits_frames(self):
        # 0x3 与 10x2 跨度 12 可合并；0x3 与 14x3 跨度 17 不可合并
        p = plan_batch(rows((0, 3), (14, 3)), 2, False, 10, 1000)
        self.assertTrue(p["feasible"])
        self.assertEqual(p["request_frame_count"], 2)
        p2 = plan_batch(rows((0, 3), (10, 2)), 2, False, 10, 1000)
        self.assertEqual(p2["request_frame_count"], 1)
        self.assertEqual(p2["frames"][0]["start"], 0)
        self.assertEqual(p2["frames"][0]["qty"], 12)

    def test_exact_frame_budget(self):
        # 两条不可合并请求 => 最少 2 帧；上限 2 可行，上限 1 无解
        p = plan_batch(rows((0, 3), (14, 3)), 2, False, 2, 1000)
        self.assertTrue(p["feasible"])
        p_bad = plan_batch(rows((0, 3), (14, 3)), 2, False, 1, 1000)
        self.assertFalse(p_bad["feasible"])
        self.assertIn("请求帧", p_bad["reason"])
        self.assertEqual(p_bad["best_effort"]["request_frame_count"], 2)

    def test_exact_byte_budget_with_clear(self):
        # 清零夹在两条不可合并读之间：3 帧，TX=24，RX=11+8+11=30，共 54
        p = plan_batch(rows((0, 3), (14, 3)), 1, True, 5, 54)
        self.assertTrue(p["feasible"])
        self.assertEqual(p["request_frame_count"], 3)
        self.assertEqual((p["tx_bytes"], p["rx_bytes"], p["total_bytes"]),
                         (24, 30, 54))
        p_bad = plan_batch(rows((0, 3), (14, 3)), 1, True, 5, 53)
        self.assertFalse(p_bad["feasible"])
        self.assertIn("字节", p_bad["reason"])

    def test_no_cross_clear_merge(self):
        # 清零两侧各一条可合并请求，但帧不得跨越清零点 => 仍为 3 帧
        p = plan_batch(rows((0, 2), (1, 2)), 1, True, 10, 1000)
        kinds = [f["kind"] for f in p["frames"]]
        self.assertEqual(kinds, ["read", "clear", "read"])
        self.assertEqual(p["request_frame_count"], 3)

    def test_clear_at_edges(self):
        p0 = plan_batch(rows((0, 2), (4, 2)), 0, True, 10, 1000)
        self.assertEqual([f["kind"] for f in p0["frames"]],
                         ["clear", "read"])
        p2 = plan_batch(rows((0, 2), (4, 2)), 2, True, 10, 1000)
        self.assertEqual([f["kind"] for f in p2["frames"]],
                         ["read", "clear"])

    def test_malformed_input(self):
        _, err = validate_requests([{"start": "", "qty": 1}])
        self.assertIn("缺失", err)
        _, err = validate_requests(["not-a-dict"])
        self.assertIn("格式错误", err)

    def test_prefers_fewer_frames_then_bytes(self):
        # (0,2) 与 (2,2) 可拆可并：并帧少 8TX+8RX => 选并帧
        p = plan_batch(rows((0, 2), (2, 2)), 2, False, 10, 1000)
        self.assertEqual(p["request_frame_count"], 1)
        frame = p["frames"][0]
        self.assertEqual((frame["start"], frame["qty"]), (0, 4))
        self.assertEqual(frame["covers"], [0, 1])

    def test_fewest_frames_within_both_limits(self):
        # (0,1) 与 (15,1) 合并成 1 帧要读满 16 个寄存器（45 字节），字节超限；
        # 拆成 2 帧只收发 30 字节，在帧数上限 2 内可行 => 应选 2 帧方案，
        # 而不是拿“理论最少帧”的 45 字节直接报无解。
        p = plan_batch(rows((0, 1), (15, 1)), 2, False, 2, 35)
        self.assertTrue(p["feasible"])
        self.assertEqual(p["request_frame_count"], 2)
        self.assertEqual(p["total_bytes"], 30)
        self.assertEqual([(f["start"], f["qty"]) for f in p["frames"]],
                         [(0, 1), (15, 1)])

    def test_infeasible_reports_bytes_when_frames_enough(self):
        # 1 帧理论最优但上限只给 1 帧时，若字节不够，提示帧数上限内最少字节
        p = plan_batch(rows((0, 5)), 1, False, 1, 10)
        self.assertFalse(p["feasible"])
        self.assertIn("最少需收发", p["reason"])
        self.assertEqual(p["best_effort"]["request_frame_count"], 1)

    def test_infeasible_reports_minimum_frames(self):
        # 每条请求各占一帧，2 帧上限 1 => 提示最低 2 帧
        p = plan_batch(rows((0, 3), (14, 3)), 2, False, 1, 1000)
        self.assertFalse(p["feasible"])
        self.assertIn("最少也需要 2 个请求帧", p["reason"])
        self.assertEqual(p["frames"], [])


if __name__ == "__main__":
    unittest.main()
