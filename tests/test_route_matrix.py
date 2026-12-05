"""Deterministic route and recovery checks. No model downloads or GPU required."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


PRODUCT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PRODUCT / "skills/media-workspace/scripts"))
import pipeline


class ReceiptTests(unittest.TestCase):
    def test_missing_corrupt_and_superseded_receipt(self):
        cfg = pipeline.config.DEFAULTS
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            video = home / "audio.wav"
            video.write_bytes(b"voice fixture")
            digest = pipeline.identity.sha256_file(video)
            job = {"task_id": "current", "attempt_id": "retry", "batch_index": 10,
                   "asset_id": "material", "artifact_dir": "products", "artifact_prefix": "source",
                   "generation_input": str(video), "expected_sha256": digest}
            task = {"video": video, "kind": "needs_model", "generation_job": job}
            product_dir = home / job["artifact_dir"]
            product_dir.mkdir()
            products = {}
            for kind in ("transcript", "subtitle"):
                path = product_dir / cfg["naming"][kind].format(stem="source")
                path.write_bytes(b"fixture")
                products[kind] = {"name": path.name, "bytes": path.stat().st_size,
                                  "sha256": pipeline.identity.sha256_file(path)}
            receipt = {"task_id": "current", "attempt_id": "retry", "index": 10, "asset_id": "material",
                       "output_dir": str(product_dir), "prefix": "source", "schema": 1,
                       "status": "ok", "ok": True, "exit_code": 0,
                       "input_sha256": digest, "products": products}
            receipts = home / "receipts"
            receipts.mkdir()
            expected = receipts / "current.receipt.json"
            stale = receipts / "old.receipt.json"
            stale.write_text(json.dumps({**receipt, "task_id": "old", "attempt_id": "first"}), encoding="utf-8")

            def read_receipt():
                result = pipeline.versions.collect_receipts(home, cfg, [task], "receipts")
                return result[pipeline.identity.canonical(video)]

            self.assertIn("缺少", read_receipt()["reason"])
            expected.write_text("{", encoding="utf-8")
            self.assertIn("无法解析", read_receipt()["reason"])
            expected.write_text(json.dumps(receipt), encoding="utf-8")
            self.assertTrue(read_receipt()["confirmed"])
            stale.write_text(json.dumps(receipt), encoding="utf-8")
            self.assertIn("任务 ID 重复", read_receipt()["reason"])

    def test_checkpoint_route_reports_unconfirmed_receipt_without_waiving_validation(self):
        video = Path.cwd() / "fixture.wav"
        rec = {"checkpoint_route": True, "confirmed": False, "reason": "回执无法解析或内容为空"}
        task = {"kind": "needs_model", "job": {}}
        pre_results = {pipeline.identity.canonical(video): rec}
        note = "本次生成没有已确认的成功回执基线"
        for reasons, stage in (([note], "receipt"), ([note, "字幕格式无效"], "generation")):
            status = {"critical_ok": True, "receipt_note": note, "reasons": reasons}
            with (patch.object(pipeline.versions, "assess", return_value=status),
                  patch.object(pipeline, "_batch_one") as generate):
                result = pipeline._execute_task(Path.cwd(), {}, video, None, task, pre_results=pre_results)
            self.assertFalse(result["ok"])
            self.assertEqual(result["failure_stage"], stage)
            self.assertIn(rec["reason"], result["error"])
            generate.assert_not_called()


class RouteMatrixTests(unittest.TestCase):
    def setUp(self):
        self.cfg = pipeline.config.DEFAULTS
        self.res = pipeline.resources(self.cfg)
        self.patch_env = patch.dict(os.environ, {}, clear=True)
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)
        history = patch.object(self.res, "recent_events", return_value=[])
        history.start()
        self.addCleanup(history.stop)

    def snapshot(self, gib):
        return {"memory": {"available_bytes": int(gib * 2**30),
                           "commit_available_bytes": int(gib * 2**30)},
                "cpu": {"logical": 8}, "accelerators": [{"type": "GPU"}]}

    def select(self, gib, *, genai_ready, conventional_gpu=None):
        def setup(cfg, *options):
            if "openvino-genai" in options:
                model = {"ready": genai_ready, "python": sys.executable, "model": "fp16",
                         "device": "GPU", "dtype": "fp16", "backend": "openvino-genai"}
                return {"ready": genai_ready, "alignment": model}, ""
            backend = options[options.index("--backend") + 1]
            return {"ready": backend == conventional_gpu}, ""

        with patch.object(pipeline, "check_model_setup", side_effect=setup):
            selected, _ = pipeline.doctor_batch_plan(self.cfg, self.res, self.snapshot(gib), 120, 1024)
        return selected

    def test_doctor_route_matrix(self):
        for gib, genai, gpu, mode, asr_backend, asr_device, align_backend in (
            (12, True, None, "together", "openvino", "gpu", "openvino-genai"),
            (5.65, True, None, "staged", "openvino", "gpu", "openvino-genai"),
            (12, False, "openvino", "together", "openvino", "gpu", None),
            (12, False, "transformers", "together", "transformers", "gpu", None),
            (12, False, None, "together", "transformers", "cpu", None),
        ):
            with self.subTest(gib=gib, genai=genai, conventional_gpu=gpu):
                plan = self.select(gib, genai_ready=genai, conventional_gpu=gpu)
                self.assertEqual((plan["load_mode"], plan["asr_backend"], plan["asr_device_preference"]),
                                 (mode, asr_backend, asr_device))
                self.assertEqual(plan.get("alignment", {}).get("backend"), align_backend)
                self.assertNotIn("MEDIA_ASR_BACKEND", os.environ)
                self.assertNotIn("MEDIA_ASR_DEVICE", os.environ)

    def test_explicit_cpu_is_preserved(self):
        with patch.dict(os.environ, {"MEDIA_ASR_BACKEND": "transformers", "MEDIA_ASR_DEVICE": "cpu",
                                     "MEDIA_ALIGN_BACKEND": "cpu"}):
            plan = self.select(12, genai_ready=True, conventional_gpu="openvino")
            self.assertEqual(plan["asr_device_preference"], "cpu")
            self.assertNotIn("alignment", plan)

    def test_dual_gpu_budget_and_single_lane_hint(self):
        plan = self.select(12, genai_ready=True)
        baseline = 7 * 2**30
        self.assertEqual(plan["per_job_bytes"], baseline + (baseline + 19) // 20)
        estimate = pipeline.batch_expectation(self.cfg, plan, [], 1, 10)
        self.assertIsNone(estimate["extra_memory_for_two_bytes"])

    def test_recovery_honors_plan_and_preserves_successful_item(self):
        for allow_fallback in (False, True):
            with self.subTest(allow_fallback=allow_fallback), tempfile.TemporaryDirectory() as temp:
                home = Path(temp).resolve()
                tasks = []
                for i in range(2):
                    video = home / f"asset-{i}.wav"
                    video.write_bytes(b"fixture")
                    job = {"artifact_dir": f"materials/{i}", "artifact_prefix": "source",
                           "generation_input": str(video), "task_id": f"task-{i}",
                           "attempt_id": f"attempt-{i}", "asset_id": str(i)}
                    tasks.append({"kind": "needs_model", "video": video, "job": job})
                route = self.select(12, genai_ready=True)
                fallback = route["staged_genai_fallback"] if allow_fallback else None
                attempts, timing = [], {}
                good, remaining = (pipeline.identity.canonical(item["video"]) for item in tasks)
                receipts = {good: {"confirmed": True},
                            remaining: {"confirmed": False, "reason": "missing receipt"}}

                def fake_worker(home, cfg, command, tag, **kwargs):
                    phase = command[command.index("--batch-stage") + 1]
                    items = json.loads((home / command[command.index("--batch-file") + 1]).read_bytes())
                    attempts.append((phase, [row["task_id"] for row in items]))
                    if phase == "align":
                        self.assertIn("--genai-align-model", command)
                        receipts[remaining]["confirmed"] = True
                    return phase != "both"

                new_job = {**tasks[1]["job"], "task_id": "new-task", "attempt_id": "new-attempt",
                           "artifact_dir": "materials/new-attempt"}
                with (patch.object(self.res, "probe", return_value=self.snapshot(12)),
                      patch.object(pipeline.config, "transcribe_python", return_value=""),
                      patch.object(pipeline, "wait_batch_budget", return_value=True),
                      patch.object(pipeline.versions, "collect_receipts", return_value=receipts),
                      patch.object(pipeline, "new_generation_job", return_value=new_job) as renew,
                      patch.object(pipeline, "run_streamed", side_effect=fake_worker),
                      redirect_stdout(StringIO()), redirect_stderr(StringIO())):
                    success, _ = pipeline.batch_transcribe_reuse(
                        home, self.cfg, tasks, "fp32", "cache/receipts", route, fallback, timing)
                expected = [("both", ["task-0", "task-1"])]
                if allow_fallback:
                    expected += [("asr", ["new-task"]), ("align", ["new-task"])]
                    renew.assert_called_once()
                    self.assertEqual(timing["staged_fallback_reason"], "combined_worker_failure")
                else:
                    renew.assert_not_called()
                    self.assertNotIn("staged_fallback_reason", timing)
                self.assertEqual(attempts, expected)
                self.assertEqual(success, allow_fallback)


if __name__ == "__main__":
    unittest.main()
