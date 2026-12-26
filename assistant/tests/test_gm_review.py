"""gm_review 离线单元测试：项目映射、去重提醒、强制 preview→apply 两步闸门与审计日志。"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dashboard"))
import gm_mcp
import gm_review


class TestGmReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmp.name, "gm_review_state.json")
        self.audit_file = os.path.join(self.tmp.name, "gm_review_audit.jsonl")
        self.detail_file = os.path.join(self.tmp.name, "gm_review_details.json")
        self.events_file = os.path.join(self.tmp.name, "events.jsonl")
        self.alerts = []
        self.projects = [
            {"name": "BubbleWord3", "aliases": ["bub3"], "gm_app": "custom_bw_slug"},
            {"name": "FoodFlow1", "aliases": ["food_flow1"]},
            {"name": "MergeX11", "aliases": ["mx11"]},
        ]
        self.patches = [
            mock.patch.object(gm_review, "STATE_FILE", self.state_file),
            mock.patch.object(gm_review, "AUDIT_FILE", self.audit_file),
            mock.patch.object(gm_review, "DETAIL_CACHE_FILE", self.detail_file),
            mock.patch.object(gm_review, "EVENTS_FILE", self.events_file),
            mock.patch.object(gm_mcp, "auth_status", return_value={"auth_ok": True, "needs_reauth": False, "last_error": ""}),
        ]
        for p in self.patches:
            p.start()
        gm_review.reset_runtime_cache()
        gm_review.init(
            projects_fn=lambda: self.projects,
            notify_fn=lambda t, s, b, spoken=None: self.alerts.append((t, s, b)),
        )

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        gm_review.reset_runtime_cache()
        self.tmp.cleanup()

    def test_project_mapping_priority_and_no_fuzzy_match(self):
        m1 = gm_review.match_project({"app": "custom_bw_slug", "name": "Whatever"}, self.projects)
        self.assertEqual(m1, {"project": "BubbleWord3", "mapped_by": "gm_app", "unmapped": False})

        m2 = gm_review.match_project({"app": "food_flow_1", "name": ""}, self.projects)
        self.assertEqual(m2, {"project": "FoodFlow1", "mapped_by": "exact", "unmapped": False})

        # 不做模糊子串匹配：mergex11_clone 不能误匹配到 MergeX11
        m3 = gm_review.match_project({"app": "mergex11_clone", "name": "MX11 Copy"}, self.projects)
        self.assertTrue(m3["unmapped"])
        self.assertEqual(m3["project"], "")

    def test_sync_dedup_alerts_and_merge_overflow(self):
        apps = [{"app": "custom_bw_slug", "name": "BubbleWord3"}]
        pending_items = [
            {"id": "p1", "platform": "android", "code_num": 101, "scene": "hot", "status": 0, "applicant": "alice"},
            {"id": "p2", "platform": "iphone", "code_num": 102, "scene": "normal", "status": 0, "applicant": "bob"},
        ]
        with mock.patch.object(gm_mcp, "list_my_apps", return_value=apps), \
             mock.patch.object(gm_mcp, "list_resource_publishes", side_effect=lambda app, **kw: pending_items if kw.get("status") == 0 else []):
            s1 = gm_review.sync_once(force=True, force_apps=True)
            self.assertEqual(s1["pending"], 2)
            self.assertEqual(len(self.alerts), 2)
            # 第二次同步不再重复提醒
            gm_review.sync_once(force=True)
            self.assertEqual(len(self.alerts), 2)

        # 超过 3 条新增：合并成一条汇总提醒
        self.alerts.clear()
        more = [{"id": f"n{i}", "platform": "android", "code_num": 200 + i, "status": 0} for i in range(5)]
        with mock.patch.object(gm_mcp, "list_resource_publishes", side_effect=lambda app, **kw: more if kw.get("status") == 0 else []):
            gm_review.sync_once(force=True)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("5", self.alerts[0][1])

    def test_preview_apply_gate_and_audit(self):
        preview_resp = {
            "plan_id": "plan_99",
            "changes": [{"field": "status", "from": 0, "to": 7}],
            "impact": "立即发布到正式资源桶",
            "warnings": ["不可撤销"],
        }
        with mock.patch.object(gm_mcp, "preview_resource_publish_action", return_value=preview_resp):
            pv = gm_review.preview_action("custom_bw_slug", "abc123", "approve", remark="验收通过")
        self.assertEqual(pv["plan_id"], "plan_99")
        self.assertEqual(pv["impact"], "立即发布到正式资源桶")

        # 未确认必须拒绝
        with self.assertRaises(ValueError):
            gm_review.apply_plan("plan_99", confirm=False)

        # 执行一次并记录审计
        with mock.patch.object(gm_mcp, "apply_resource_publish_change", return_value={"status": "started"}) as m_apply, \
             mock.patch.object(gm_review, "trigger_refresh"):
            out = gm_review.apply_plan("plan_99", confirm=True)
        self.assertTrue(out["ok"])
        self.assertEqual(m_apply.call_count, 1)

        # plan 一次性消费，不能重放
        with self.assertRaises(ValueError):
            gm_review.apply_plan("plan_99", confirm=True)

        audits = gm_review.list_audit()
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["action"], "approve")
        self.assertTrue(audits[0]["ok"])

    def test_expired_plan_rejected_and_apply_error_audited(self):
        with mock.patch.object(gm_mcp, "preview_resource_publish_action", return_value={"plan_id": "p_exp"}):
            gm_review.preview_action("custom_bw_slug", "id_exp", "reject", remark="有问题")
        gm_review._plans["p_exp"]["expires_at"] = int(time.time()) - 1
        with self.assertRaises(ValueError):
            gm_review.apply_plan("p_exp", confirm=True)

        with mock.patch.object(gm_mcp, "preview_resource_publish_action", return_value={"plan_id": "p_fail"}):
            gm_review.preview_action("custom_bw_slug", "id_fail", "approve")
        with mock.patch.object(gm_mcp, "apply_resource_publish_change", side_effect=gm_mcp.GmMcpError("申请人不能审批自己的申请")):
            res = gm_review.apply_plan("p_fail", confirm=True)
        self.assertFalse(res["ok"])
        self.assertIn("申请人不能审批自己的申请", res["error"])
        self.assertEqual(gm_review.list_audit()[0]["ok"], False)

    def test_inaccessible_apps_hidden_and_cache_query_used(self):
        apps = [
            {"app": "custom_bw_slug", "name": "BubbleWord3"},
            {"app": "jigsaw1", "name": "Jigaws1"},
            {"app": "radish_rush", "name": "Radish Rush"},
        ]

        def fake_list(app, **kw):
            if app == "jigsaw1":
                raise gm_mcp.GmMcpError("该项目 GM 当前无法访问(jigsaw1-gm.dragonplus.com:HTTP 503)")
            if app == "radish_rush":
                raise gm_mcp.GmMcpError("GM 拒绝了身份(errno=4 Invalid Admin Info)")
            if kw.get("status") == 0:
                return []
            return [{
                "id": "ok1",
                "platform": "iphone",
                "code_num": 10,
                "scene": "normal",
                "scene_text": "普通(不备份)",
                "status": 9,
                "status_text": "上传成功",
                "apply_remark": "IOS-V1.0.8资源。",
                "approve_remark": "通过",
                "applicant": "朱水金",
                "approver": "陈德怀",
                "diff_url": "https://example.com/diff.csv",
                "created_at": "2026-12-22T06:25:01.952Z",
                "updated_at": "2026-12-22T06:27:41.841Z",
            }]

        with mock.patch.object(gm_mcp, "list_my_apps", return_value=apps), \
             mock.patch.object(gm_mcp, "list_resource_publishes", side_effect=fake_list) as m_list:
            sm = gm_review.sync_once(force=True, force_apps=True)
            self.assertEqual(sm["apps_count"], 1)
            self.assertEqual(sm["hidden_apps_count"], 2)
            self.assertEqual(sm["last_error"], "")
            visible = gm_review.list_apps()
            self.assertEqual([a["app"] for a in visible], ["custom_bw_slug"])

            # 聚合查询走本地缓存，不再次触发 MCP 请求
            before_calls = m_list.call_count
            res = gm_review.query_publishes()
            self.assertEqual(res["source"], "cache")
            self.assertEqual(m_list.call_count, before_calls)
            self.assertEqual(len(res["items"]), 1)
            it = res["items"][0]
            self.assertEqual(it["remark"], "IOS-V1.0.8资源。")
            self.assertEqual(it["approve_remark"], "通过")
            self.assertEqual(it["diff_url"], "https://example.com/diff.csv")
            self.assertEqual(it["status_label"], "上传成功")

    def test_detail_cache_and_upload_timing(self):
        # 终态详情二次读取命中本地持久化缓存
        sample = {"publish": {"id": "d1", "status": 9}, "diff": {"available": True, "total_files": 10, "add": 10}}
        with mock.patch.object(gm_mcp, "get_resource_publish", return_value=sample) as m_det:
            r1 = gm_review.get_publish_detail("custom_bw_slug", "d1")
            r2 = gm_review.get_publish_detail("custom_bw_slug", "d1")
            self.assertFalse(r1["cached"])
            self.assertTrue(r2["cached"])
            self.assertEqual(m_det.call_count, 1)

        # 通过 CSM 审批通过后，状态变为上传成功时记录精确 CDN 上传耗时
        with mock.patch.object(gm_mcp, "preview_resource_publish_action", return_value={"plan_id": "p_t1"}):
            gm_review.preview_action("custom_bw_slug", "t1", "approve")
        with mock.patch.object(gm_mcp, "apply_resource_publish_change", return_value={"status": "started"}), \
             mock.patch.object(gm_review, "trigger_refresh"):
            gm_review.apply_plan("p_t1", confirm=True)
        gm_review._state["upload_timings"]["custom_bw_slug:t1"]["approved_at"] = time.time() - 95
        with mock.patch.object(gm_mcp, "get_resource_publish", return_value={"publish": {"id": "t1", "status": 9}, "diff": {}}):
            res = gm_review.get_publish_detail("custom_bw_slug", "t1", force=True)
        self.assertGreaterEqual(res["upload_timing"]["upload_duration_sec"], 94)

    def test_dingtalk_cdn_notification_timing_match(self):
        lines = [
            {"time": "2026-12-25 20:34:49", "chat": "ProjectASMR2开发", "content": "动态资源发布结果通知：projectasmr2/android/v1_0_7/上传成功，cdn缓存清理成功！"},
            {"time": "2026-12-25 20:35:00", "chat": "ProjectASMR2开发", "content": "动态资源发布结果通知：回滚成功，projectasmr2/android/v1_0_7/，cdn缓存清理成功！"},
        ]
        with open(self.events_file, "w", encoding="utf-8") as f:
            for obj in lines:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        pub = {
            "id": "p_asmr",
            "status": 9,
            "platform": "android",
            "apply_remark": "安卓 v1.0.7版本",
            "updated_at": "2026-12-25 19:58:05",
        }
        m = gm_review._match_cdn_notification("project_asmr2", pub)
        self.assertIsNotNone(m)
        self.assertEqual(m["source"], "dingtalk_cdn")
        self.assertEqual(m["upload_duration_sec"], 2204)  # 36分44秒
        self.assertEqual(m["cdn_done_at"], "2026-12-25 20:34:49")

    def test_upload_progress_cached_for_in_progress_items(self):
        with mock.patch.object(gm_mcp, "check_resource_publish_progress", return_value={"remaining": 42, "total": 100}):
            data = gm_review.check_progress("custom_bw_slug", "up1")
        self.assertEqual(data["remaining"], 42)
        it7 = {"id": "up1", "status": 7}
        gm_review._attach_timing(it7, "custom_bw_slug", "up1")
        self.assertEqual(it7["progress"]["data"]["remaining"], 42)
        it9 = {"id": "up1", "status": 9}
        gm_review._attach_timing(it9, "custom_bw_slug", "up1")
        self.assertNotIn("progress", it9)

    def test_single_app_query_matches_aggregate_cache_and_timings(self):
        with open(self.events_file, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "time": "2026-12-25 20:34:49",
                "chat": "ProjectASMR2开发",
                "content": "动态资源发布结果通知：custombwslug/android/v1_0_7/上传成功，cdn缓存清理成功！",
            }, ensure_ascii=False) + "\n")
        pub_raw = {
            "id": "same1", "platform": "android", "code_num": 21, "scene": "normal",
            "status": 9, "status_text": "上传成功", "apply_remark": "安卓 v1.0.7版本",
            "updated_at": "2026-12-25T11:58:05.959Z", "created_at": "2026-12-25T11:55:53.197Z",
        }
        with mock.patch.object(gm_mcp, "list_my_apps", return_value=[{"app": "custom_bw_slug", "name": "BubbleWord3"}]), \
             mock.patch.object(gm_mcp, "list_resource_publishes", side_effect=lambda app, **kw: [] if kw.get("status") == 0 else [pub_raw]) as m_list:
            gm_review.sync_once(force=True, force_apps=True)
            calls_after_sync = m_list.call_count
            all_res = gm_review.query_publishes()
            one_res = gm_review.query_publishes(app="custom_bw_slug")
            # 单项目查询也走缓存，字段与 CDN 耗时完全一致
            self.assertEqual(m_list.call_count, calls_after_sync)
            self.assertEqual(all_res["source"], "cache")
            self.assertEqual(one_res["source"], "cache")
            self.assertEqual(all_res["items"][0]["upload_duration_sec"], 2204)
            self.assertEqual(one_res["items"][0]["upload_duration_sec"], 2204)

    def test_user_hide_and_restore_app(self):
        with mock.patch.object(gm_mcp, "list_my_apps", return_value=[{"app": "custom_bw_slug", "name": "BW3"}, {"app": "find_tm3", "name": "FT3"}]):
            gm_review.list_apps(force_refresh=True)
            gm_review.set_app_hidden("find_tm3", True)
            self.assertEqual([a["app"] for a in gm_review.list_apps()], ["custom_bw_slug"])
            all_inc = gm_review.list_apps(include_hidden=True)
            self.assertEqual(len(all_inc), 2)
            self.assertTrue(next(a for a in all_inc if a["app"] == "find_tm3")["user_hidden"])
            self.assertEqual(gm_review.summary()["user_hidden_count"], 1)
            gm_review.set_app_hidden("find_tm3", False)
            self.assertEqual(len(gm_review.list_apps()), 2)
            self.assertEqual(gm_review.summary()["user_hidden_count"], 0)

            # 自定义显示名独立于 CSM 项目配置
            gm_review.set_app_label("find_tm3", "寻宝3")
            ft3 = next(a for a in gm_review.list_apps() if a["app"] == "find_tm3")
            self.assertEqual(ft3["label"], "寻宝3")
            self.assertEqual(ft3["display_name"], "寻宝3")
            gm_review.set_app_label("find_tm3", "")
            ft3 = next(a for a in gm_review.list_apps() if a["app"] == "find_tm3")
            self.assertEqual(ft3["label"], "")


if __name__ == "__main__":
    unittest.main()
