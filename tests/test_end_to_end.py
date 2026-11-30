"""端到端测试：Flask 服务 + 伪终端从站，真实收发 Modbus RTU 报文。"""
import time
import unittest

from rtu_lab.app import create_app
from rtu_lab.batch import BatchService
from rtu_lab.meter import SampleMeter
from rtu_lab import modbus


def base_payload(**over):
    p = {
        "requests": [{"start": 0, "qty": 4},
                     {"start": 2, "qty": 3},
                     {"start": 40, "qty": 16}],
        "include_clear": True,
        "clear_position": 2,
        "max_frames": 5,
        "max_bytes": 200,
        "timeout": 0.6,
        "no_reply": False,
    }
    p.update(over)
    return p


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.meter = SampleMeter()
        cls.service = BatchService(cls.meter)

    @classmethod
    def tearDownClass(cls):
        cls.meter.close()

    def setUp(self):
        self.meter.set_no_reply(False)
        self.meter.reset_readings()
        time.sleep(0.05)

    def test_01_full_batch_with_clear(self):
        res = self.service.run(base_payload())
        self.assertEqual(res["status"], "completed")
        s = res["summary"]
        # 前两条可并入一帧（0..6），第三条独立，加 FC06 => 3 帧
        self.assertEqual(s["frames_sent"], 3)
        self.assertTrue(s["within_limits"])
        self.assertTrue(s["meter_cleared"])
        # 清零前读数非零
        pre = [r for r in res["readings"] if r["frame_seq"] == 1]
        self.assertTrue(all(v > 0 for r in pre for v in r["values"]))
        # 清零后第三条读到全 0
        post = [r for r in res["readings"] if r["request_index"] == 3][0]
        self.assertTrue(all(v == 0 for v in post["values"]))
        # 字节统计与帧明细一致
        self.assertEqual(s["tx_bytes"], sum(f["tx_bytes"] for f in res["frames"]))
        self.assertEqual(s["rx_bytes"], sum(f["rx_bytes"] for f in res["frames"]))
        self.assertEqual(s["tx_bytes"], 24)  # 3 帧 × 8
        # 合并帧读 5 个寄存器：15 字节；FC06 回执 8；末帧读 16 个：37
        self.assertEqual(s["rx_bytes"], 15 + 8 + 37)

    def test_02_infeasible_does_not_send(self):
        before = self.meter.snapshot()
        res = self.service.run(base_payload(max_bytes=10))
        self.assertEqual(res["status"], "infeasible")
        self.assertEqual(res["frames"], [])
        after = self.meter.snapshot()
        self.assertEqual(before["registers"], after["registers"])
        self.assertEqual(before["stats"]["frames_seen"], after["stats"]["frames_seen"])

    def test_03_no_reply_keeps_readings_and_stops(self):
        # 两条读，清零夹中间；无回执时第二条读必须停发
        payload = base_payload(
            requests=[{"start": 0, "qty": 2}, {"start": 10, "qty": 2}],
            clear_position=1, no_reply=True,
        )
        res = self.service.run(payload)
        self.assertEqual(res["status"], "clear_unconfirmed")
        s = res["summary"]
        self.assertTrue(s["clear_unconfirmed"])
        self.assertTrue(s["stopped_early"])
        # 实发：前置读 + FC06，共 2 帧；后置读标记 skipped
        self.assertEqual(s["frames_sent"], 2)
        self.assertEqual(s["frames_skipped"], 1)
        timeout_frames = [f for f in res["frames"] if f["status"] == "timeout"]
        self.assertEqual(len(timeout_frames), 1)
        self.assertEqual(timeout_frames[0]["kind"], "clear")
        self.assertTrue(any(f["status"] == "skipped" for f in res["frames"]))
        # 表内读数保留（未清零）
        snap = self.meter.snapshot()
        self.assertFalse(snap["cleared"])
        self.assertTrue(all(v > 0 for v in snap["registers"]))
        # 逐条读数：清零前一条成功，清零后一条标记 skipped（停发）
        self.assertEqual(len(res["readings"]), 2)
        ok_rows = [r for r in res["readings"] if r["status"] == "ok"]
        skipped_rows = [r for r in res["readings"] if r["status"] == "skipped"]
        self.assertEqual(len(ok_rows), 1)
        self.assertEqual(len(skipped_rows), 1)
        self.assertEqual(ok_rows[0]["request_index"], 1)
        self.assertTrue(all(v > 0 for v in ok_rows[0]["values"]))
        self.assertEqual(skipped_rows[0]["values"], [])

    def test_04_recover_after_no_reply_disabled(self):
        self.meter.set_no_reply(False)
        res = self.service.run(base_payload(
            requests=[{"start": 0, "qty": 1}],
            include_clear=False, max_bytes=1000))
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["frames"][0]["status"], "ok")

    def test_05_bad_crc_is_dropped_by_meter(self):
        self.meter.reset_readings()
        good = modbus.build_read_request(1, 0, 2)
        bad = good[:-2] + b"\x00\x00"
        self.meter.port.reset_input_buffer()
        self.meter.port.write(bad)
        time.sleep(0.2)
        self.assertEqual(self.meter.port.in_waiting, 0)
        snap = self.meter.snapshot()
        self.assertEqual(snap["stats"]["crc_errors"], 1)
        self.assertEqual(snap["stats"]["frames_seen"], 0)

    def test_06_malformed_payload_returns_error(self):
        res = self.service.run(base_payload(requests=[{"start": "", "qty": 1}]))
        # 非法参数在规划阶段被拒，整批不发且不触碰串口
        self.assertIn(res["status"], ("error", "infeasible"))
        self.assertEqual(res["frames"], [])
        reason = res.get("reason") or (res.get("plan") or {}).get("reason", "")
        self.assertIn("整数", reason)

    def test_07_flask_routes(self):
        app = create_app()
        client = app.test_client()
        self.assertEqual(client.get("/").status_code, 200)
        r = client.get("/api/meter")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()["registers"]), 64)
        r = client.post("/api/batch/run", json=base_payload(max_bytes=1))
        self.assertEqual(r.get_json()["status"], "infeasible")
        r = client.post("/api/batch/plan", json=base_payload())
        self.assertTrue(r.get_json()["feasible"])

    def test_08_nested_short_read_returns_full_slice(self):
        # 长读段 (0,10) 包住短读段 (2,2)：一帧读 0..9，短请求必须完整拿到 2 个值
        res = self.service.run(base_payload(
            requests=[{"start": 0, "qty": 10}, {"start": 2, "qty": 2}],
            include_clear=False, clear_position=2, max_frames=5, max_bytes=200))
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["summary"]["frames_sent"], 1)
        frame = res["frames"][0]
        self.assertEqual((frame["start"], frame["qty"]), (0, 10))
        by_req = {r["request_index"]: r for r in res["readings"]}
        self.assertEqual(by_req[1]["values"],
                         [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000])
        self.assertEqual(by_req[2]["values"], [300, 400])
        self.assertEqual(by_req[2]["status"], "ok")
        # 帧明细中的请求覆盖关系与实际切片一致
        self.assertEqual(frame["covers"], [0, 1])

    def test_09_split_when_merged_exceeds_bytes(self):
        # 合并 16 寄存器需要 45 字节，超 35 字节上限；拆成两帧 30 字节可发，
        # 应在限额内选帧数最少（2 帧）而不是误报整批超限
        res = self.service.run(base_payload(
            requests=[{"start": 0, "qty": 1}, {"start": 15, "qty": 1}],
            include_clear=False, clear_position=2, max_frames=2, max_bytes=35))
        self.assertEqual(res["status"], "completed")
        s = res["summary"]
        self.assertEqual(s["frames_sent"], 2)
        self.assertEqual((s["tx_bytes"], s["rx_bytes"], s["total_bytes"]),
                         (16, 14, 30))
        self.assertTrue(s["within_limits"])

    def test_10_infeasible_reports_min_frames_or_bytes(self):
        app = create_app()
        client = app.test_client()
        # 帧数不够：清零前一条、清零后一条 => 至少 3 帧
        r = client.post("/api/batch/run", json=base_payload(
            requests=[{"start": 0, "qty": 3}, {"start": 20, "qty": 3}],
            clear_position=1, max_frames=2, max_bytes=1000)).get_json()
        self.assertEqual(r["status"], "infeasible")
        self.assertIn("最少也需要 3 个请求帧", r["plan"]["reason"])
        # 帧数够、字节不够：提示帧数上限内最少收发字节
        r = client.post("/api/batch/run", json=base_payload(
            requests=[{"start": 0, "qty": 1}, {"start": 15, "qty": 1}],
            include_clear=False, max_frames=2, max_bytes=29)).get_json()
        self.assertEqual(r["status"], "infeasible")
        self.assertIn("最少需收发 30 字节", r["plan"]["reason"])
        self.assertEqual(r["plan"]["best_effort"]["request_frame_count"], 2)


if __name__ == "__main__":
    unittest.main()
