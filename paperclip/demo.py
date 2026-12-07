#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
可跑示例：用本机 HTTP 请求模拟裁剪与换夹（不控制硬件）。

场景（11×9 样板）：
- 保留格三个连通岛：外框 FRAME、上岛 I1（仅北边第4格触边）、下岛 I2（仅南边第4格触边）。
- 两处连桥：QA（I1↔I2 的 3 格去除区）、QB（I2↔FRAME 的 2 格去除区）。
- 初始压夹压在正面上沿第0~3格，挡住了 LEFT 区域的周边线 → 规划须先夹后松换夹。
- 中途老师声明“南边第4格夹印区不能再夹” → 旧单作废，从当前纸况重排，
  新单通过一次翻面到背面落夹继续推进直至剪完。
- 另演示：竞争剪裁单互斥（409）、版本号校验（409）、无解时上报仍在纸上的目标区域。
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8791
BASE = f"http://127.0.0.1:{PORT}"

GRID = [
    "KKK.K.KKK",  # r0 ：上沿，第4格是上岛 I1 的触边尖
    "K...K...K",
    "K..KKK..K",
    "K..KKK..K",
    "K..K.K..K",  # 中间一列是连桥 QA（待去除）
    "K..K.K..K",
    "K..K.K..K",
    "K...K.KKK",
    "K..KKK..K",  # 右侧两格是连桥 QB（待去除）
    "K...K.KKK",
    "KKK.K.KKK",  # r10：下沿，第4格是下岛 I2 的触边尖
]


def req(method, path, body=None, expect=(200,)):
    data = None if body is None else json.dumps(body).encode("utf-8")
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r) as resp:
            code, payload = resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        code, payload = e.code, json.loads(e.read().decode("utf-8"))
    assert code in expect, f"{method} {path} -> {code}（期望 {expect}）：{payload}"
    return code, payload


def show_grid(paper, title):
    print(f"    {title}（朝上面={paper['face']} 版本={paper['version']} "
          f"已剪={paper['counts']['cut']} 待剪={paper['counts']['removes_present']}）")
    for line in paper["grid_view"]:
        print("      " + line)


def show_sheet(sheet, title):
    zh = {"COMPLETE": "可全部剪完", "STUCK": "无法全部剪完"}
    print(f"    {title}：剪裁单#{sheet['id']} 状态={sheet['status']} "
          f"结论={zh.get(sheet['outcome'], sheet['outcome'])} 基准版本={sheet['base_version']}")
    for st in sheet["steps"]:
        mark = "✔" if st["status"] == "CONFIRMED" else " "
        print(f"      [{mark}] 步骤{st['seq']:>2} {st['type']:<12} {st['explain']}")
    if sheet["remaining_regions"]:
        regs = "、".join(f"{r['size']}格区域(首格{r['cells_view'][0]})"
                         for r in sheet["remaining_regions"])
        print(f"      无法继续时仍在纸上的目标区域：{regs}")


def confirm_all(sheet_id, version, upto=None, log=print):
    """按顺序确认步骤，返回最新版本号"""
    _c, sheet = req("GET", f"/sheets/{sheet_id}")
    for st in sheet["steps"]:
        if upto is not None and st["seq"] > upto:
            break
        if st["status"] == "CONFIRMED":
            continue
        _c, out = req("POST", f"/sheets/{sheet_id}/steps/{st['seq']}/confirm",
                      {"expected_version": version})
        version = out["paper"]["version"]
        log(f"      确认步骤{st['seq']:>2}：{st['explain']}  -> 纸况版本 {version}")
    return version


def main():
    tmp = tempfile.mkdtemp(prefix="paperclip_demo_")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py"),
         "--port", str(PORT), "--db", os.path.join(tmp, "demo.db")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                req("GET", "/health")
                break
            except Exception:
                time.sleep(0.1)
        print("=" * 74)
        print("纸艺教室 · 镂空纸窗剪裁单演示（两处连桥 / 一次翻面 / 夹印限制变动）")
        print("=" * 74)

        print("\n[1] 建立纸张与样板（K=保留格，x=待去除格，·=已剪空）")
        _c, paper = req("POST", "/papers", {
            "name": "双桥窗花", "width": 9, "height": 11, "grid": GRID,
            "initial_clamps": [{"side": "N", "a": 0, "b": 3}]}, expect=(201,))
        pid = paper["id"]
        show_grid(paper, f"纸张#{pid} 初始（初始压夹：正面上沿第0~3格）")
        assert paper["counts"]["removes_present"] == 45

        print("\n[2] 生成剪裁单 #1（系统规划：直接剪 -> 换夹 -> 必要时翻面）")
        _c, sheet1 = req("POST", f"/papers/{pid}/sheets", {}, expect=(201,))
        show_sheet(sheet1, "剪裁单#1")
        assert sheet1["outcome"] == "COMPLETE"
        assert any(s["type"] == "CLAMP_ADD" for s in sheet1["steps"]) and \
               any(s["type"] == "CLAMP_REMOVE" for s in sheet1["steps"]), "应包含先夹后松的换夹"

        print("\n[3] 操作员按步骤确认：先剪两刀（RIGHT、连桥QA）")
        v = confirm_all(sheet1["id"], paper["version"], upto=2)

        print("\n[4] 出现竞争剪裁单 #2：新单一出，旧单即被取代，不能替同一张纸推进到不同纸况")
        _c, sheet2 = req("POST", f"/papers/{pid}/sheets", {}, expect=(201,))
        code, err = req("POST", f"/sheets/{sheet1['id']}/steps/3/confirm",
                        {"expected_version": v}, expect=(409,))
        print(f"      旧单#{sheet1['id']} 继续确认被拒（{code}）：{err['error']}")
        code, err = req("POST", f"/sheets/{sheet2['id']}/steps/1/confirm",
                        {"expected_version": 999}, expect=(409,))
        print(f"      错误版本号确认被拒（{code}）：{err['error']}")
        print("      改在有效单 #2 上继续确认三步（连桥QB、两处镂空）")
        v = confirm_all(sheet2["id"], v, upto=3)
        _c, paper = req("GET", f"/papers/{pid}")
        show_grid(paper, "已剪 RIGHT/QA/QB/两处镂空后")

        print("\n[5] 老师中途声明：南边(下沿)第4格夹印区不能再夹（下岛I2唯一的触边点）")
        _c, out = req("POST", f"/papers/{pid}/restrictions",
                      {"side": "S", "a": 4, "b": 4, "note": "该处纸面已有夹印，禁止再夹"},
                      expect=(201,))
        print(f"      旧单 {out['invalidated_sheets']} 已作废，剩余动作从当前纸况重排：")
        sheet3 = out["new_sheet"]
        show_sheet(sheet3, "剪裁单#3（重排）")
        flips = [s for s in sheet3["steps"] if s["type"] == "FLIP"]
        assert len(flips) == 1, "重排后的单子应恰好包含一次翻面"
        assert sheet3["outcome"] == "COMPLETE"

        print("\n[6] 步骤纪律：跳步确认被拒；已确认步骤可幂等重放（不重复推进纸况）")
        v = out["paper"]["version"]
        code, err = req("POST", f"/sheets/{sheet3['id']}/steps/2/confirm",
                        {"expected_version": v}, expect=(409,))
        print(f"      跳步确认被拒（{code}）：{err['error']}")
        _c, out1 = req("POST", f"/sheets/{sheet3['id']}/steps/1/confirm",
                       {"expected_version": v})
        v = out1["paper"]["version"]
        _c, out2 = req("POST", f"/sheets/{sheet3['id']}/steps/1/confirm",
                       {"expected_version": v})
        assert out2["idempotent"] is True and out2["paper"]["version"] == v
        print(f"      步骤1幂等重放：版本仍为 {v}，纸况未被重复推进")

        print("\n[7] 逐步确认剪裁单 #3 剩余步骤：先夹背面 -> 松正面 -> 翻面 -> 背面落夹 -> 剪完")
        v = confirm_all(sheet3["id"], v)
        _c, paper = req("GET", f"/papers/{pid}")
        show_grid(paper, "全部完成后")
        assert paper["counts"]["removes_present"] == 0, "所有待去除格应已剪完"
        _c, sheet3 = req("GET", f"/sheets/{sheet3['id']}")
        assert sheet3["status"] == "DONE"
        print("      ✔ 全部目标区域已剪除，支撑约束全程满足，翻面一次")

        print("\n[8] 无解情形：同样的样板，但下沿第4格两面都被禁夹")
        _c, paper2 = req("POST", "/papers", {
            "name": "禁夹窗花", "width": 9, "height": 11, "grid": GRID,
            "initial_clamps": [{"side": "N", "a": 0, "b": 3}],
            "forbidden": [{"side": "S", "a": 4, "b": 4, "face": "FRONT", "note": "正面禁夹"},
                          {"side": "S", "a": 4, "b": 4, "face": "BACK", "note": "背面禁夹"}]},
            expect=(201,))
        _c, sheet4 = req("POST", f"/papers/{paper2['id']}/sheets", {}, expect=(201,))
        show_sheet(sheet4, "剪裁单#4（只能剪到哪就剪到哪）")
        assert sheet4["outcome"] == "STUCK"
        # 下岛 I2 唯一的触边点两面都禁夹：LEFT 与 HOLE1 必剩其一（互为生命线），
        # 规划器把更大的 LEFT 剪掉，留下 1 格的 HOLE1 —— 如实上报仍在纸上的区域。
        assert len(sheet4["remaining_regions"]) == 1 and \
               sheet4["remaining_regions"][0]["size"] == 1
        print("      可执行前缀仍照常确认：")
        v2 = confirm_all(sheet4["id"], paper2["version"])
        _c, paper2 = req("GET", f"/papers/{paper2['id']}")
        show_grid(paper2, "前缀执行完（HOLE1 因支撑无解留在纸上）")
        assert paper2["counts"]["removes_present"] == 1

        print("\n[9] 审计事件流（纸张#1）")
        _c, ev = req("GET", f"/papers/{pid}/events")
        for e in ev["events"]:
            print(f"      #{e['id']:>2} {e['type']:<18} {json.dumps(e['payload'], ensure_ascii=False)[:80]}")

        print("\n" + "=" * 74)
        print("演示完成：两处连桥、一次翻面、夹印限制变动重排、竞争单互斥、无解上报均已验证。")
        print("=" * 74)
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    main()
