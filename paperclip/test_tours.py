#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
巡展交接子系统 · 自动化测试（标准库 unittest + 真实 HTTP 子进程）

覆盖任务规格的全部关键纪律：
- 开单：现有展板成组开巡展单；教室起运板须 IDLE+有纸层+未占用；在外板须已确认到达
  校外且由指定当前单预订接棒场馆；一份单可混两类板；任一条不满足整单 4xx 回滚；
  request_id 幂等；编号唯一。
- 运单：注明本单/发出接收地/计划板/每板直接前序；前序只能是本单起点或本单已登记且
  接收地=本段发出地的运单；回校/接棒是旧单终点，不能从终点再开段；普通运输异地；
  接棒运单指定下一单且目的地=约定、可同馆；同前序可登记备选。
- 补传：msg_id 巡展内唯一；同号同运单/同端/同板集重送返回原回执，改内容 409；
  清单外板拒绝；两端+前序就绪才逐板确认；分次补齐；先传后段保留并级联；
  同次多备选同时就绪按登记序取最早，后来就绪旧备选不改判；失前序支路/下游保留扫描
  并显示无法接续；同运单异板短少互不阻挡。
- 生效：回校只解除该板占用并关闭未履行接棒及其下游；接棒确认使旧运单成为下一单起点
  凭据并立即生效、占用全程保持；占用期间贴纸/移层/挂展 409；无扫描教室板可单独撤出；
  迟到扫描与重送不改已结束路径；重启持久化与原回执；并发开单/同消息重送的一致顺序。
- 附带跑通 tour_demo.py 本机示例。

运行：python3 test_tours.py   或   python3 -m unittest -v test_tours
"""
import os
import subprocess
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import scrap_demo as sd  # noqa: E402
import test_boards as tb  # noqa: E402

RED_DOM = {"color": "朱红", "cells": [[0, 0], [0, 1]], "rotations": [0, 90]}
BLUE_SQ = {"color": "靛蓝", "cells": [[0, 0], [0, 1], [1, 0], [1, 1]], "rotations": [0]}
PURPLE_L = {"color": "藤紫", "cells": [[0, 0], [1, 0], [1, 1]],
            "rotations": [0, 90, 180, 270]}
GREEN_L4 = {"color": "草绿", "cells": [[0, 0], [0, 1], [0, 2], [0, 3]], "rotations": [0, 90]}
OCHRE_DOM = {"color": "赭石", "cells": [[0, 0], [0, 1]], "rotations": [0]}

CL = "CLASSROOM"
VA = "VA"
VB = "VB"
VC = "VC"


class TourHttpCase(tb.BoardHttpCase):
    def issue_one(self, color, spec, rid, recipient="巡展测试班"):
        body = {"request_id": f"{rid}-batch",
                "items": [{"recipient": recipient, "pieces": [dict(spec, color=color)]}]}
        _c, batch = self.req("POST", "/kits", body, expect=(201,))
        self.assertEqual(batch["allocated_count"], 1, batch)
        a = batch["allocated"][0]
        kid = a["kit_id"]
        for p in a["pieces"]:
            self.req("POST", f"/kits/{kid}/pieces/{p['ord']}/pick",
                     {"request_id": f"{rid}-pick-k{kid}-p{p['ord']}"})
        self.req("POST", f"/kits/{kid}/distribute",
                 {"request_id": f"{rid}-dist-k{kid}"})
        return kid

    def boarded(self, code="甲", color="朱红", spec=RED_DOM, rid="t", pos=(1, 1), pord=0):
        b = self.create_board(code, 6, 6)
        kid = self.issue_one(color, spec, rid)
        _c, out = self.paste(b["id"], kid, pord, 0, pos, request_id=f"{rid}-paste")
        self.assertTrue(out["receipt"]["mapping"])
        return b["id"]

    # ---- 巡展领域快捷调用 ----
    def open_tour(self, boards, code=None, name="测试巡展单", rid=None, expect=(201,),
                  extra=None):
        body = {"name": name, "boards": boards}
        if code is not None:
            body["code"] = code
        if rid is not None:
            body["request_id"] = rid
        if extra:
            body.update(extra)
        return self.req("POST", "/tours", body, expect=expect)[1]["tour"]

    def get_tour(self, tid):
        return self.req("GET", f"/tours/{tid}")[1]

    def wb(self, tid, body, expect=(201,)):
        return self.req("POST", f"/tours/{tid}/waybills", body, expect=expect)

    def scan(self, tid, wid, msg_id, end, boards, expect=(200,)):
        return self.req("POST", f"/tours/{tid}/waybills/{wid}/scans",
                        {"msg_id": msg_id, "end": end, "boards": boards}, expect=expect)[1]

    def w_start(self, tid, bid, frm=CL, to=VA, code=None, expect=(201,)):
        body = {"from": frm, "to": to,
                "boards": [{"board_id": bid, "pred": {"type": "START"}}]}
        if code:
            body["code"] = code
        return self.wb(tid, body, expect=expect)[1]["waybill_id"]

    def w_pred(self, tid, bid, pred_wid, frm, to, kind=None, next_tour=None,
               code=None, expect=(201,)):
        body = {"from": frm, "to": to,
                "boards": [{"board_id": bid,
                            "pred": {"type": "WAYBILL", "waybill_id": pred_wid}}]}
        if kind:
            body["kind"] = kind
        if next_tour is not None:
            body["next_tour_id"] = next_tour
        if code:
            body["code"] = code
        return self.wb(tid, body, expect=expect)[1]["waybill_id"]

    def confirm_leg(self, tid, wid, bid, tag):
        self.scan(tid, wid, f"{tag}-from", "FROM", [bid])
        return self.scan(tid, wid, f"{tag}-to", "TO", [bid])

    @staticmethod
    def member(tour, bid):
        return next(m for m in tour["boards"] if m["board_id"] == bid)

    @staticmethod
    def seg(tour, bid, wid):
        return next(s for m in tour["boards"] if m["board_id"] == bid
                   for s in m["segments"] if s["waybill_id"] == wid)

    def tour_count(self):
        return self.req("GET", "/tours")[1]["count"]

    def board_tour(self, bid):
        return self.get_board(bid)["tour"]


# ================================================================ 开单校验
class TourOpenValidationTests(TourHttpCase):
    def test_open_requires_nonempty_boards(self):
        self.deny("POST", "/tours", {}, 400, "boards")
        self.deny("POST", "/tours", {"boards": []}, 400, "boards")
        self.deny("POST", "/tours", {"boards": [{"board_id": "x"}]}, 400)

    def test_open_unknown_board_404_empty_board_409(self):
        empty = self.create_board("空板", 4, 4)["id"]
        self.deny("POST", "/tours", {"boards": [{"board_id": 99999, "kind": "CLASSROOM"}]},
                  404, "不存在")
        self.deny("POST", "/tours", {"boards": [{"board_id": empty, "kind": "CLASSROOM"}]},
                  409, "没有任何纸层")

    def test_open_hanging_board_rejected(self):
        b = self.boarded("甲", rid="hang-open")
        self.req("POST", f"/boards/{b}/hang", {})
        self.deny("POST", "/tours", {"boards": [{"board_id": b, "kind": "CLASSROOM"}]},
                  409, "未挂展")

    def test_classroom_open_occupies_and_code_unique_and_board_unique(self):
        b = self.boarded("甲", rid="occ-open")
        tour = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code="T1", rid="open-1")
        self.assertEqual(tour["summary"]["occupied_count"], 1)
        info = self.board_tour(b)
        self.assertTrue(info["occupied"])
        self.assertFalse(info["reusable_in_classroom"])
        self.assertEqual(info["custodian"]["code"], CL)
        self.deny("POST", "/tours",
                  {"code": "T1", "boards": [{"board_id": b, "kind": "CLASSROOM"}]},
                  409, "已存在")
        self.deny("POST", "/tours",
                  {"code": "T2", "boards": [{"board_id": b, "kind": "CLASSROOM"}]},
                  409, "占用")

    def test_open_request_id_idempotent(self):
        b = self.boarded("甲", rid="idem-open")
        body = {"request_id": "open-key", "code": "TIDEM",
                "boards": [{"board_id": b, "kind": "CLASSROOM"}]}
        c1, o1 = self.req("POST", "/tours", body, expect=(201,))
        c2, o2 = self.req("POST", "/tours", body, expect=(201,))
        self.assertEqual(o1["tour"]["id"], o2["tour"]["id"])
        self.assertEqual(self.tour_count(), 1)

    def test_mixed_order_rejected_atomically(self):
        a = self.boarded("甲", RED_DOM["color"], RED_DOM, "mix-a")
        b = self.boarded("乙", BLUE_SQ["color"], BLUE_SQ, "mix-b")
        t1 = self.open_tour([{"board_id": a, "kind": "CLASSROOM"}], code="T1", rid="mix-t1")
        self.assertEqual(self.tour_count(), 1)
        # A 已占用；混单中 A 非法 → 整单拒绝，B 也不会被开单占用
        self.deny("POST", "/tours", {"code": "T2", "boards": [
            {"board_id": a, "kind": "CLASSROOM"},
            {"board_id": b, "kind": "CLASSROOM"}]}, 409, "占用")
        self.assertEqual(self.tour_count(), 1)
        self.assertTrue(self.board_tour(a)["occupied"])
        self.assertFalse(self.board_tour(b)["occupied"])
        # 合法混单：新板 B（教室）+ 已在外板的接棒（本测试无在外板，跳过 RELAY 组合）

    def test_relay_open_requires_confirmed_offcampus_arrival(self):
        b = self.boarded("丙", PURPLE_L["color"], PURPLE_L, "relay-open")
        t1 = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code="T1")
        self.deny("POST", "/tours", {"code": "T2", "boards": [{
            "board_id": b, "kind": "RELAY", "from_tour_id": t1["id"], "relay_venue": VB}]},
            409, "尚未确认到达校外")
        self.deny("POST", "/tours", {"code": "T2b", "boards": [{
            "board_id": b, "kind": "RELAY", "from_tour_id": 999, "relay_venue": VB}]},
            404, "当前巡展单")
        self.deny("POST", "/tours", {"code": "T2c", "boards": [{
            "board_id": b, "kind": "RELAY", "from_tour_id": t1["id"]}]},
            400, "relay_venue")
        # 约定场馆不能是教室
        self.deny("POST", "/tours", {"code": "T2d", "boards": [{
            "board_id": b, "kind": "RELAY", "from_tour_id": t1["id"], "relay_venue": CL}]},
            400, "校外场馆")


# ================================================================ 运单结构校验
class WaybillValidationTests(TourHttpCase):
    def setup_board_tour(self, code="甲", rid="wbval"):
        b = self.boarded(code, RED_DOM["color"], RED_DOM, rid)
        t = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code=f"T-{rid}")
        return b, t["id"]

    def test_normal_waybill_must_have_different_locations(self):
        b, tid = self.setup_board_tour()
        self.deny("POST", f"/tours/{tid}/waybills",
                  {"from": CL, "to": CL,
                   "boards": [{"board_id": b, "pred": {"type": "START"}}]},
                  400, "必须不同")

    def test_start_pred_origin_must_be_board_start(self):
        b, tid = self.setup_board_tour()
        self.deny("POST", f"/tours/{tid}/waybills",
                  {"from": VB, "to": VA,
                   "boards": [{"board_id": b, "pred": {"type": "START"}}]},
                  409, "起点")

    def test_waybill_board_must_belong_to_tour(self):
        b1, tid = self.setup_board_tour("甲", "wbmem")
        b2 = self.boarded("乙", BLUE_SQ["color"], BLUE_SQ, "wbmem2")
        self.deny("POST", f"/tours/{tid}/waybills",
                  {"from": CL, "to": VA,
                   "boards": [{"board_id": b2, "pred": {"type": "START"}}]},
                  409, "名单中")

    def test_pred_waybill_rules(self):
        b, tid = self.setup_board_tour("甲", "wbpred")
        w1 = self.w_start(tid, b, CL, VA, code="W1")
        # 前序不存在 / 不属于本单
        self.deny("POST", f"/tours/{tid}/waybills",
                  {"from": VA, "to": VB,
                   "boards": [{"board_id": b,
                               "pred": {"type": "WAYBILL", "waybill_id": 9999}}]},
                  409, "已登记")
        # 前序接收地 != 本段发出地
        self.deny("POST", f"/tours/{tid}/waybills",
                  {"from": CL, "to": VB,
                   "boards": [{"board_id": b,
                               "pred": {"type": "WAYBILL", "waybill_id": w1}}]},
                  409, "接收地点")
        # 合法链式登记
        w2 = self.w_pred(tid, b, w1, VA, VB, code="W2")
        self.assertGreater(w2, w1)

    def test_cannot_chain_after_return_terminal(self):
        b, tid = self.setup_board_tour("甲", "term")
        w1 = self.w_start(tid, b, CL, VA)
        wr = self.w_pred(tid, b, w1, VA, CL)
        self.confirm_leg(tid, w1, b, "t-w1")
        self.confirm_leg(tid, wr, b, "t-wr")
        self.assertTrue(self.board_tour(b)["reusable_in_classroom"])
        # 从回校终点再开旧单段 → 拒绝
        self.deny("POST", f"/tours/{tid}/waybills",
                  {"from": CL, "to": VB,
                   "boards": [{"board_id": b,
                               "pred": {"type": "WAYBILL", "waybill_id": wr}}]},
                  409, "终点")

    def test_relay_waybill_booking_and_destination_rules(self):
        b, tid = self.setup_board_tour("甲", "relaywb")
        w1 = self.w_start(tid, b, CL, VB)
        self.confirm_leg(tid, w1, b, "rv-w1")
        t2 = self.open_tour([{"board_id": b, "kind": "RELAY", "from_tour_id": tid,
                               "relay_venue": VB}], code="T2", rid="rv-t2")
        # 接棒运单未指定下一单
        self.deny("POST", f"/tours/{tid}/waybills",
                  {"from": VB, "to": VB, "kind": "RELAY",
                   "boards": [{"board_id": b, "pred": {"type": "WAYBILL", "waybill_id": w1}}]},
                  400, "next_tour_id")
        # 下一单不存在
        self.deny("POST", f"/tours/{tid}/waybills",
                  {"from": VB, "to": VB, "kind": "RELAY", "next_tour_id": 9999,
                   "boards": [{"board_id": b, "pred": {"type": "WAYBILL", "waybill_id": w1}}]},
                  404, "下一巡展单")
        # 目的地与约定不一致
        self.deny("POST", f"/tours/{tid}/waybills",
                  {"from": VB, "to": VC, "kind": "RELAY", "next_tour_id": t2["id"],
                   "boards": [{"board_id": b, "pred": {"type": "WAYBILL", "waybill_id": w1}}]},
                  409, "不一致")
        # 合法同馆接棒
        wr = self.w_pred(tid, b, w1, VB, VB, kind="RELAY", next_tour=t2["id"])
        self.assertIsNotNone(wr)

    def test_waybill_request_id_idempotent(self):
        b, tid = self.setup_board_tour("甲", "wbidem")
        body = {"request_id": "wb-key", "from": CL, "to": VA,
                "boards": [{"board_id": b, "pred": {"type": "START"}}]}
        c1, o1 = self.wb(tid, body)
        c2, o2 = self.wb(tid, body)
        self.assertEqual((c1, c2), (201, 201))
        self.assertEqual(o1["waybill_id"], o2["waybill_id"])
        tour = self.get_tour(tid)
        self.assertEqual(len(tour["waybills"]), 1)


# ================================================================ 补传与逐板认定
class ScanSettlementTests(TourHttpCase):
    def setup_leg(self, code="甲", color=RED_DOM["color"], spec=RED_DOM, rid="scan",
                  frm=CL, to=VA):
        b = self.boarded(code, color, spec, rid)
        t = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code=f"T-{rid}")
        w = self.w_start(t["id"], b, frm, to)
        return b, t["id"], w

    def test_two_ends_required_and_multiple_messages_accumulate(self):
        b, tid, w = self.setup_leg(rid="ends")
        self.scan(tid, w, "m-from-1", "FROM", [b])
        t = self.get_tour(tid)
        s = self.seg(t, b, w)
        self.assertEqual(s["state"], "PENDING")
        self.assertEqual(s["missing_ends"], ["TO"])
        self.assertEqual(s["diagnosis"]["code"], "MISSING_SCAN")
        # 接收端第一次补扫 → 确认
        out = self.scan(tid, w, "m-to-1", "TO", [b])
        self.assertEqual(out["settlements"][0]["newly_confirmed"][0]["waybill_id"], w)
        t = self.get_tour(tid)
        self.assertEqual(self.seg(t, b, w)["state"], "CONFIRMED")
        # 同端另一条消息再次扫到同板：不重复认定
        out2 = self.scan(tid, w, "m-to-2", "TO", [b])
        self.assertEqual(out2["settlements"][0]["newly_confirmed"], [])
        t = self.get_tour(tid)
        self.assertEqual(self.seg(t, b, w)["confirm_op_seq"],
                         out["settlements"][0]["newly_confirmed"][0]["op_seq"])

    def test_message_id_replay_original_receipt_and_conflicts(self):
        b, tid, w = self.setup_leg(rid="msgid")
        body_scan = {"msg_id": "m1", "end": "FROM", "boards": [b]}
        c1, o1 = self.req("POST", f"/tours/{tid}/waybills/{w}/scans", body_scan, expect=(200,))
        c2, o2 = self.req("POST", f"/tours/{tid}/waybills/{w}/scans", body_scan, expect=(200,))
        self.assertEqual((c1, c2), (200, 200))
        self.assertEqual(o1["message"]["id"], o2["message"]["id"])
        self.assertEqual(o2["message"]["msg_id"], "m1")
        # 同号改板集 / 改端 → 409
        self.deny("POST", f"/tours/{tid}/waybills/{w}/scans",
                  {"msg_id": "m1", "end": "FROM", "boards": []}, 400)  # 空板集 400 先拦
        b2 = self.boarded("乙", BLUE_SQ["color"], BLUE_SQ, "msgid2")
        self.deny("POST", f"/tours/{tid}/waybills/{w}/scans",
                  {"msg_id": "m1", "end": "FROM", "boards": [b2]}, 409, "唯一")
        self.deny("POST", f"/tours/{tid}/waybills/{w}/scans",
                  {"msg_id": "m1", "end": "TO", "boards": [b]}, 409, "唯一")
        # 清单外的板不能上报（b2 不在 w 计划内）
        self.deny("POST", f"/tours/{tid}/waybills/{w}/scans",
                  {"msg_id": "m-off", "end": "FROM", "boards": [b2]}, 409, "清单外")
        # 巡展内 msg_id 跨运单也唯一（w2 是 w 的合法后段）
        w2 = self.w_pred(tid, b, w, VA, VB)
        self.deny("POST", f"/tours/{tid}/waybills/{w2}/scans",
                  {"msg_id": "m1", "end": "FROM", "boards": [b]}, 409, "唯一")

    def test_late_downstream_scans_are_retained_then_cascade(self):
        b, tid, w1 = self.setup_leg(rid="cascade", frm=CL, to=VA)
        w2 = self.w_pred(tid, b, w1, VA, VB)
        # 后段两端先齐
        self.confirm_leg(tid, w2, b, "down")
        t = self.get_tour(tid)
        s2 = self.seg(t, b, w2)
        self.assertEqual(s2["state"], "PENDING")
        self.assertEqual(s2["diagnosis"]["code"], "WAIT_PREDECESSOR")
        self.assertTrue(s2["scan_ends"]["FROM"]["scanned"])
        self.assertTrue(s2["scan_ends"]["TO"]["scanned"])
        # 前段补齐 → 同事务级联
        out = self.confirm_leg(tid, w1, b, "up")
        chain = [c["waybill_id"] for c in out["settlements"][0]["newly_confirmed"]]
        self.assertEqual(chain, [w1, w2])
        t = self.get_tour(tid)
        s1, s2b = self.seg(t, b, w1), self.seg(t, b, w2)
        self.assertEqual((s1["state"], s2b["state"]), ("CONFIRMED", "CONFIRMED"))
        self.assertLess(s1["confirm_op_seq"], s2b["confirm_op_seq"])
        path = self.board_tour(b)["confirmed_path"]
        self.assertEqual([e["waybill_id"] for e in path], [w1, w2])
        self.assertEqual(path[-1]["to"]["code"], VB)

    def test_boards_on_same_waybill_settle_independently(self):
        a = self.boarded("甲", RED_DOM["color"], RED_DOM, "ind-a")
        b = self.boarded("乙", BLUE_SQ["color"], BLUE_SQ, "ind-b")
        tour = self.open_tour([{"board_id": a, "kind": "CLASSROOM"},
                               {"board_id": b, "kind": "CLASSROOM"}], code="TIND")
        tid = tour["id"]
        w = self.wb(tid, {"from": CL, "to": VA, "boards": [
            {"board_id": a, "pred": {"type": "START"}},
            {"board_id": b, "pred": {"type": "START"}}]})[1]["waybill_id"]
        self.scan(tid, w, "m-f-both", "FROM", [a, b])
        self.scan(tid, w, "m-to-a", "TO", [a])
        t = self.get_tour(tid)
        self.assertEqual(self.seg(t, a, w)["state"], "CONFIRMED")
        sb = self.seg(t, b, w)
        self.assertEqual(sb["state"], "PENDING")
        self.assertEqual(sb["missing_ends"], ["TO"])
        # 乙的接收端补扫不影响已确认的甲
        self.scan(tid, w, "m-to-b", "TO", [b])
        t = self.get_tour(tid)
        self.assertEqual(self.seg(t, b, w)["state"], "CONFIRMED")
        self.assertEqual(self.seg(t, a, w)["state"], "CONFIRMED")

    def test_concurrent_same_message_id_all_replay_one_message(self):
        b, tid, w = self.setup_leg(rid="race-msg")
        barrier = threading.Barrier(8)
        results = []

        def worker():
            barrier.wait()
            code, payload = sd.call(self.base, "POST",
                                   f"/tours/{tid}/waybills/{w}/scans",
                                   {"msg_id": "race-msg-1", "end": "FROM", "boards": [b]})
            results.append((code, payload.get("message", {}).get("id")))

        ts = [threading.Thread(target=worker) for _ in range(8)]
        for x in ts:
            x.start()
        for x in ts:
            x.join(timeout=30)
        self.assertEqual(len(results), 8)
        self.assertTrue(all(c == 200 for c, _ in results), results)
        self.assertEqual(len({mid for _, mid in results}), 1, results)
        msgs = self.get_tour(tid)["messages"]
        self.assertEqual([m for m in msgs if m["msg_id"] == "race-msg-1"].__len__(), 1)

    def test_concurrent_tour_open_same_board_exactly_one_wins(self):
        b = self.boarded("甲", rid="race-open")
        barrier = threading.Barrier(8)
        results = []

        def worker(i):
            barrier.wait()
            code, payload = sd.call(self.base, "POST", "/tours", {
                "code": f"RACE-{i}", "request_id": f"race-open-{i}",
                "boards": [{"board_id": b, "kind": "CLASSROOM"}]})
            results.append((code, payload.get("error", "")))

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for x in ts:
            x.start()
        for x in ts:
            x.join(timeout=30)
        wins = [r for r in results if r[0] == 201]
        loses = [r for r in results if r[0] == 409]
        self.assertEqual(len(wins), 1, results)
        self.assertEqual(len(loses), 7, results)
        self.assertEqual(self.tour_count(), 1)
        self.assertTrue(self.board_tour(b)["occupied"])


# ================================================================ 回校 / 撤出 / 权限
class ReturnAndReuseTests(TourHttpCase):
    def two_board_tour(self):
        a = self.boarded("甲", RED_DOM["color"], RED_DOM, "ret-a")
        b = self.boarded("乙", BLUE_SQ["color"], BLUE_SQ, "ret-b")
        t = self.open_tour([{"board_id": a, "kind": "CLASSROOM"},
                            {"board_id": b, "kind": "CLASSROOM"}], code="TRET")
        tid = t["id"]
        w = self.wb(tid, {"from": CL, "to": VA, "boards": [
            {"board_id": a, "pred": {"type": "START"}},
            {"board_id": b, "pred": {"type": "START"}}]})[1]["waybill_id"]
        wr_a = self.w_pred(tid, a, w, VA, CL)
        return a, b, tid, w, wr_a

    def test_return_releases_only_that_board_and_restores_apis(self):
        a, b, tid, w, wr_a = self.two_board_tour()
        self.confirm_leg(tid, w, a, "w-a")
        self.confirm_leg(tid, w, b, "w-b")
        self.confirm_leg(tid, wr_a, a, "ra")
        ta = self.board_tour(a)
        tb = self.board_tour(b)
        self.assertFalse(ta["occupied"])
        self.assertTrue(ta["reusable_in_classroom"])
        self.assertEqual(ta["custodian"]["code"], CL)
        self.assertTrue(tb["occupied"])
        self.assertEqual(tb["custodian"]["code"], VA)
        # 回校板可重新贴新纸、重新挂展（使用权限随回校事务一起恢复）
        green_kid = self.issue_one(GREEN_L4["color"], GREEN_L4, "a-green")
        c, out = self.paste(a, green_kid, 0, 0, (3, 1), request_id="a-paste-green",
                            expect=(201,))
        self.assertEqual(c, 201)
        self.req("POST", f"/boards/{a}/hang", {"request_id": "a-rehang"})
        # 仍在外的 B：挂展/贴入/移层全部 409
        self.deny("POST", f"/boards/{b}/hang", {}, 409, "巡展")
        self.paste(b, 9999, 0, 0, (1, 1), expect=(409,))
        c0 = self.create_board("丙", 6, 6)["id"]
        payload = self.deny("POST", f"/boards/{b}/move", {
            "target_board_id": c0, "cells": [[1, 1], [1, 2]], "peel": [1, 1],
            "rotation": 0, "position": [0, 0]}, 409, "巡展")
        self.assertIn("占用", payload["error"])

    def test_early_withdraw_classroom_board_without_scans(self):
        b = self.boarded("甲", rid="withdraw")
        t = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code="TW")
        tid = t["id"]
        w = self.w_start(tid, b, CL, VA)  # 登记了运单但没有任何扫描
        out = self.req("POST", f"/tours/{tid}/boards/{b}/withdraw", {}, expect=(200,))[1]
        self.assertTrue(out["withdrawn"])
        tour = self.get_tour(tid)
        self.assertEqual(self.member(tour, b)["state"], "WITHDRAWN")
        self.assertEqual(self.seg(tour, b, w)["state"], "BLOCKED")
        self.assertEqual(self.seg(tour, b, w)["block_reason"], "BOARD_WITHDRAWN")
        info = self.board_tour(b)
        self.assertFalse(info["occupied"])
        self.assertTrue(info["reusable_in_classroom"])
        # 幂等撤出
        out2 = self.req("POST", f"/tours/{tid}/boards/{b}/withdraw", {}, expect=(200,))[1]
        self.assertTrue(out2["idempotent"])
        # 撤出后可正常挂展
        self.req("POST", f"/boards/{b}/hang", {})
        # RELAY 板不能走教室撤出
        b2 = self.boarded("乙", BLUE_SQ["color"], BLUE_SQ, "withdraw2")
        t1 = self.open_tour([{"board_id": b2, "kind": "CLASSROOM"}], code="TW2")
        w1 = self.w_start(t1["id"], b2, CL, VB)
        self.confirm_leg(t1["id"], w1, b2, "w2")
        t2 = self.open_tour([{"board_id": b2, "kind": "RELAY", "from_tour_id": t1["id"],
                              "relay_venue": VB}], code="TW3")
        self.deny("POST", f"/tours/{t2['id']}/boards/{b2}/withdraw", {}, 409, "在外接棒板")

    def test_withdraw_rejected_after_any_scan(self):
        b = self.boarded("甲", rid="withdraw-scan")
        tid = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code="TWS")["id"]
        w = self.w_start(tid, b, CL, VA)
        self.scan(tid, w, "m-f", "FROM", [b])
        self.deny("POST", f"/tours/{tid}/boards/{b}/withdraw", {}, 409, "扫描命中")
        self.assertTrue(self.board_tour(b)["occupied"])


# ================================================================ 接棒 / 备选 / 取消
class RelayAndAlternativeTests(TourHttpCase):
    def arrived_board(self, code="丙", color=PURPLE_L["color"], spec=PURPLE_L, rid="relay"):
        b = self.boarded(code, color, spec, rid)
        t1 = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code=f"T1-{rid}")
        tid = t1["id"]
        w1 = self.w_start(tid, b, CL, VB)
        self.confirm_leg(tid, w1, b, f"{rid}-w1")
        return b, tid, w1

    def test_same_venue_relay_cascade_tiebreak_and_return(self):
        b, t1, w1 = self.arrived_board(rid="tie")
        t2 = self.open_tour([{"board_id": b, "kind": "RELAY", "from_tour_id": t1,
                              "relay_venue": VB}], code="T2-tie", rid="t2-open")
        tid2 = t2["id"]
        r = self.w_pred(t1, b, w1, VB, VB, kind="RELAY", next_tour=tid2, code="R9")
        a1 = self.w_start(tid2, b, VB, VC, code="A1")
        a2 = self.w_start(tid2, b, VB, VA, code="A2")
        ret = self.w_pred(tid2, b, a1, VC, CL, code="RET")
        # 后续段扫描先齐（先传后段 + 起点未生效）
        self.confirm_leg(tid2, a1, b, "a1")
        self.confirm_leg(tid2, a2, b, "a2")
        self.confirm_leg(tid2, ret, b, "ret")
        t = self.get_tour(tid2)
        self.assertEqual(self.seg(t, b, a1)["diagnosis"]["code"], "WAIT_START_EFFECTIVE")
        self.assertEqual(self.seg(t, b, ret)["diagnosis"]["code"], "WAIT_PREDECESSOR")
        # 接棒运单只补发出端：尚未确认
        self.scan(t1, r, "r-from", "FROM", [b])
        self.assertEqual(self.seg(self.get_tour(t1), b, r)["state"], "PENDING")
        out = self.scan(t1, r, "r-to", "TO", [b])
        chain = [c["waybill_id"] for c in out["settlements"][0]["newly_confirmed"]]
        self.assertEqual(chain, [r, a1, ret])
        blocked = {x["waybill_id"]: x["reason"] for x in out["settlements"][0]["newly_blocked"]}
        self.assertEqual(blocked.get(a2), "ALTERNATIVE_NOT_SELECTED")
        t1f, t2f = self.get_tour(t1), self.get_tour(tid2)
        self.assertEqual(self.seg(t1f, b, r)["state"], "CONFIRMED")
        self.assertEqual(self.member(t1f, b)["state"], "HANDED_RELAY")
        self.assertEqual(self.member(t2f, b)["state"], "RETURNED")
        self.assertEqual(self.seg(t2f, b, a1)["state"], "CONFIRMED")
        self.assertEqual(self.seg(t2f, b, a2)["block_reason"], "ALTERNATIVE_NOT_SELECTED")
        self.assertEqual(self.seg(t2f, b, ret)["state"], "CONFIRMED")
        info = self.board_tour(b)
        self.assertFalse(info["occupied"])
        self.assertEqual(info["custodian"]["code"], CL)
        codes = [(e["tour_id"], e["waybill_id"], e["to"]["code"])
                 for e in info["confirmed_path"]]
        self.assertEqual(codes, [(t1, w1, VB), (t1, r, VB), (tid2, a1, VC),
                                 (tid2, ret, CL)])

    def test_late_ready_alternative_cannot_reverse(self):
        b, tid, w1 = self.arrived_board(code="甲", color=RED_DOM["color"],
                                        spec=RED_DOM, rid="latealt")
        w2 = self.w_start(tid, b, CL, VC, code="ALT-LATE")  # 同起点后登记备选
        # w1 已在 arrived_board 中确认 → w2 立刻因起点已用被阻断
        t = self.get_tour(tid)
        self.assertEqual(self.seg(t, b, w2)["block_reason"], "START_ALREADY_USED")
        # 后来才补齐 w2 两端扫描：保留扫描但不改判
        out = self.confirm_leg(tid, w2, b, "late")
        self.assertEqual(out["settlements"][0]["newly_confirmed"], [])
        t = self.get_tour(tid)
        self.assertEqual(self.seg(t, b, w2)["state"], "BLOCKED")
        self.assertEqual(self.seg(t, b, w1)["state"], "CONFIRMED")
        path_ids = [e["waybill_id"] for e in self.board_tour(b)["confirmed_path"]]
        self.assertEqual(path_ids, [w1])

    def test_losing_branch_downstream_inherits_block_and_keeps_scans(self):
        b = self.boarded("甲", RED_DOM["color"], RED_DOM, "branch")
        tid = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code="TBR")["id"]
        wa = self.w_start(tid, b, CL, VA, code="A-earliest")
        wb = self.w_start(tid, b, CL, VB, code="B-loser")
        wc = self.w_pred(tid, b, wb, VB, VC, code="C-after-loser")
        # 只补齐最早备选 wa → wa 确认；wb 失去起点；挂在 wb 之后的 wc 随支路无法接续
        self.confirm_leg(tid, wa, b, "br-a")
        t = self.get_tour(tid)
        self.assertEqual(self.seg(t, b, wa)["state"], "CONFIRMED")
        self.assertEqual(self.seg(t, b, wb)["block_reason"], "START_ALREADY_USED")
        self.assertEqual(self.seg(t, b, wc)["block_reason"], "PREDECESSOR_BLOCKED")
        # 下游迟到的两端扫描照常保留，但不能改判
        self.confirm_leg(tid, wc, b, "br-c")
        t = self.get_tour(tid)
        sc = self.seg(t, b, wc)
        self.assertEqual(sc["state"], "BLOCKED")
        self.assertEqual(sc["block_reason"], "PREDECESSOR_BLOCKED")
        self.assertTrue(all(v["scanned"] for v in sc["scan_ends"].values()))
        self.assertEqual(self.board_tour(b)["confirmed_path"][-1]["waybill_id"], wa)

    def test_pending_relay_uniqueness_and_return_closes_booking_downstream(self):
        b, t1, w1 = self.arrived_board(code="乙", color=BLUE_SQ["color"],
                                        spec=BLUE_SQ, rid="cancel")
        t2 = self.open_tour([{"board_id": b, "kind": "RELAY", "from_tour_id": t1,
                              "relay_venue": VB}], code="T2-cancel")
        tid2 = t2["id"]
        # 已有未履行接棒预订 → 不能再从 T1 预订第二个后继
        self.deny("POST", "/tours", {"code": "T3-cancel", "boards": [{
            "board_id": b, "kind": "RELAY", "from_tour_id": t1, "relay_venue": VB}]},
            409, "尚未接棒")
        # T2 下游段先扫齐
        d = self.w_start(tid2, b, VB, VA, code="DOWN")
        self.confirm_leg(tid2, d, b, "down")
        # T1 中为该预订登记未履行接棒运单 + 一个回校备选段
        r = self.w_pred(t1, b, w1, VB, VB, kind="RELAY", next_tour=tid2, code="RELAY-W")
        ret = self.w_pred(t1, b, w1, VB, CL, code="RET-W")
        # 回校段确认（r 无扫描，作为同前序备选被关闭）
        out = self.confirm_leg(t1, ret, b, "ret")
        effects = [e["type"] for s in out["settlements"] for e in s["effects"]]
        self.assertIn("RETURNED", effects)
        self.assertIn("RELAY_BOOKING_CANCELLED", effects)
        t1f, t2f = self.get_tour(t1), self.get_tour(tid2)
        self.assertEqual(self.member(t1f, b)["state"], "RETURNED")
        self.assertEqual(self.member(t2f, b)["state"], "CANCELLED")
        sd_seg = self.seg(t2f, b, d)
        r_seg = self.seg(t1f, b, r)
        self.assertEqual(sd_seg["block_reason"], "RESERVATION_CANCELLED")
        self.assertTrue(sd_seg["scan_ends"]["FROM"]["scanned"]
                        and sd_seg["scan_ends"]["TO"]["scanned"])
        self.assertEqual(r_seg["block_reason"], "BOOKING_CANCELLED")
        self.assertFalse(self.board_tour(b)["occupied"])
        self.assertEqual(self.tour_count(), 2)  # 被拒的 T3 未创建
        # 回校后板可重新挂展
        self.req("POST", f"/boards/{b}/hang", {})

    def test_cross_venue_relay_then_return_in_next_tour(self):
        b = self.boarded("丁", OCHRE_DOM["color"], OCHRE_DOM, "cross")
        t1 = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code="T1-cross")["id"]
        w1 = self.w_start(t1, b, CL, VA)           # 先到城东馆
        self.confirm_leg(t1, w1, b, "c1")
        # 约定接棒场馆是河西馆（与当前地点不同），接棒运单本身是一段跨馆运输
        t2 = self.open_tour([{"board_id": b, "kind": "RELAY", "from_tour_id": t1,
                              "relay_venue": VB}], code="T2-cross")["id"]
        r = self.w_pred(t1, b, w1, VA, VB, kind="RELAY", next_tour=t2)
        self.confirm_leg(t1, r, b, "c-r")
        self.assertEqual(self.seg(self.get_tour(t1), b, r)["state"], "CONFIRMED")
        info = self.board_tour(b)
        self.assertTrue(info["occupied"])
        self.assertEqual(info["current_tour_id"], t2)
        self.assertEqual(info["custodian"]["code"], VB)
        # 下一单从约定场馆回校
        back = self.w_start(t2, b, VB, CL)
        self.confirm_leg(t2, back, b, "c-back")
        info = self.board_tour(b)
        self.assertFalse(info["occupied"])
        self.assertEqual(info["custodian"]["code"], CL)

    def test_ended_path_unchanged_by_late_scan_and_replay(self):
        b, t1, w1 = self.arrived_board(code="甲", rid="history")
        t2 = self.open_tour([{"board_id": b, "kind": "RELAY", "from_tour_id": t1,
                              "relay_venue": VB}], code="T2-hist")["id"]
        r = self.w_pred(t1, b, w1, VB, VB, kind="RELAY", next_tour=t2)
        back = self.w_start(t2, b, VB, CL)
        self.confirm_leg(t1, r, b, "h-r")
        self.confirm_leg(t2, back, b, "h-back")
        before = [e["op_seq"] for e in self.board_tour(b)["confirmed_path"]]
        # 旧段迟到的新扫描消息 + 原消息重送
        self.scan(t1, w1, "late-extra-from", "FROM", [b])
        code, replay = sd.call(self.base, "POST",
                               f"/tours/{t1}/waybills/{r}/scans",
                               {"msg_id": "h-r-to", "end": "TO", "boards": [b]})
        self.assertEqual(code, 200)
        self.assertEqual(replay["message"]["msg_id"], "h-r-to")
        after = [e["op_seq"] for e in self.board_tour(b)["confirmed_path"]]
        self.assertEqual(before, after)  # 已结束路径与占用不变


# ================================================================ 重启
class TourRestartTests(TourHttpCase):
    def test_tour_continues_after_restart_and_receipt_replays(self):
        b = self.boarded("甲", rid="restart-tour")
        tid = self.open_tour([{"board_id": b, "kind": "CLASSROOM"}], code="T-RST")["id"]
        w = self.w_start(tid, b, CL, VA)
        self.scan(tid, w, "rst-from", "FROM", [b])
        # 重启
        port = int(self.base.rsplit(":", 1)[1])
        sd.stop(self.proc)
        self.proc, self.base = sd.launch(self.db, port)
        t = self.get_tour(tid)
        self.assertEqual(self.seg(t, b, w)["state"], "PENDING")
        self.assertEqual(self.seg(t, b, w)["missing_ends"], ["TO"])
        # 重启后补接收端 → 继续认定
        out = self.scan(tid, w, "rst-to", "TO", [b])
        self.assertEqual(out["settlements"][0]["newly_confirmed"][0]["waybill_id"], w)
        # 重放重启前的消息返回原回执
        code, replay = sd.call(self.base, "POST",
                               f"/tours/{tid}/waybills/{w}/scans",
                               {"msg_id": "rst-from", "end": "FROM", "boards": [b]})
        self.assertEqual(code, 200)
        self.assertEqual(replay["message"]["msg_id"], "rst-from")
        self.assertEqual(replay["message"]["id"],
                         self.get_tour(tid)["messages"][0]["id"])
        # 再走回校并再次重启核对终态
        wr = self.w_pred(tid, b, w, VA, CL)
        self.confirm_leg(tid, wr, b, "rst-ret")
        sd.stop(self.proc)
        self.proc, self.base = sd.launch(self.db, port)
        info = self.board_tour(b)
        self.assertFalse(info["occupied"])
        self.assertEqual(info["custodian"]["code"], CL)
        t = self.get_tour(tid)
        self.assertEqual(self.member(t, b)["state"], "RETURNED")
        self.assertEqual(self.seg(t, b, wr)["state"], "CONFIRMED")


# ================================================================ 示例脚本
class TourDemoScriptTests(unittest.TestCase):
    def test_tour_demo_script_end_to_end(self):
        proc = subprocess.run([sys.executable, os.path.join(HERE, "tour_demo.py")],
                              cwd=HERE, capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0,
                         f"tour_demo.py 失败：\nSTDOUT:\n{proc.stdout[-4000:]}\n"
                         f"STDERR:\n{proc.stderr[-4000:]}")
        self.assertIn("巡展交接演示完成", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
