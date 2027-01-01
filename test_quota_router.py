import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import quota_router as router


class QuotaRouterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.queue = self.root / "queue"
        self.project = self.root / "project"
        self.log = self.project / "routing.log"
        self.state_path = self.project / "engines.json"
        self.state = router.seed_state()

    def tearDown(self):
        self.temp.cleanup()

    def make_runner(self, engine):
        runner = self.queue / ("run-{}-runner.py".format(engine))
        runner.parent.mkdir(parents=True, exist_ok=True)
        runner.write_text("# runner marker\n", encoding="utf-8")
        return runner

    def test_failover_selects_next_free_engine_after_first_is_zero(self):
        self.make_runner("fcc")
        self.state["engines"][0]["quota_state"] = "zero"
        self.state["engines"][1]["working_dir"] = str(self.root / "fcc-work")
        spec = self.project / "spec.md"
        spec.parent.mkdir(parents=True)
        spec.write_text("Build a safe local tool.\n", encoding="utf-8")

        result = router.route_task(
            self.state, spec, "build", self.root / "artifact.txt",
            queue_root=self.queue, project_root=self.project, log_path=self.log,
            state_path=self.state_path,
        )

        self.assertEqual(result["engine"], "fcc")
        self.assertEqual(result["status"], "queued")
        self.assertTrue(Path(result["task_file"]).is_file())
        task_content = Path(result["task_file"]).read_text(encoding="utf-8")
        # Assert correct queue format
        self.assertRegex(Path(result["task_file"]).name, r"^\d{8}-\d{4}-.*\.md$")
        self.assertTrue(task_content.startswith("# Task:"))
        self.assertIn("---", task_content)
        self.assertIn("code_only: true", task_content)
        self.assertIn("engine: fcc", task_content)
        self.assertIn("ROUTE", self.log.read_text(encoding="utf-8"))

    def test_done_without_artifact_is_recorded_as_falsedone(self):
        passed, result = router.record_verification(
            self.state, self.root / "missing-output.txt", "copilot", self.log,
            state_path=self.state_path,
        )

        self.assertFalse(passed)
        self.assertEqual(result["result"], "falsedone")
        self.assertEqual(self.state["last_verification"]["result"], "falsedone")
        self.assertEqual(self.state["engines"][0]["last_run_result"], "falsedone")
        self.assertIn("falsedone", self.log.read_text(encoding="utf-8"))

    def test_falsedone_automatically_queues_next_free_engine(self):
        self.make_runner("copilot")
        self.make_runner("fcc")
        self.state["engines"][0]["working_dir"] = str(self.root / "copilot-work")
        self.state["engines"][1]["working_dir"] = str(self.root / "fcc-work")
        spec = self.project / "spec.md"
        spec.parent.mkdir(parents=True)
        spec.write_text("Produce a local artifact.\n", encoding="utf-8")
        expected = self.root / "expected.txt"
        first = router.route_task(
            self.state, spec, "build", expected, queue_root=self.queue,
            project_root=self.project, log_path=self.log, state_path=self.state_path,
        )

        passed, result = router.record_verification(
            self.state, expected, first["engine"], self.log,
            state_path=self.state_path, queue_root=self.queue,
            project_root=self.project,
        )

        self.assertFalse(passed)
        self.assertEqual(result["result"], "falsedone")
        self.assertEqual(result["failover"]["engine"], "fcc")
        self.assertIn("FAILOVER", self.log.read_text(encoding="utf-8"))

    def test_all_engines_zero_waits_with_recheck_time(self):
        for engine in self.state["engines"]:
            engine["quota_state"] = "zero"
        spec = self.root / "spec.md"
        spec.write_text("Task.\n", encoding="utf-8")
        result = router.route_task(
            self.state, spec, "simple", self.root / "out.txt",
            queue_root=self.queue, project_root=self.project, log_path=self.log,
            state_path=self.state_path,
        )
        self.assertEqual(result["status"], "waiting")
        self.assertTrue(result["recheck_at"])
        self.assertIn("WAIT", self.log.read_text(encoding="utf-8"))

    def test_spec_is_copied_into_engine_working_directory(self):
        self.make_runner("copilot")
        workdir = self.root / "copilot-work"
        self.state["engines"][0]["working_dir"] = str(workdir)
        spec = self.root / "outside" / "request.md"
        spec.parent.mkdir()
        spec.write_text("External specification contents.\n", encoding="utf-8")

        result = router.route_task(
            self.state, spec, "research", self.root / "answer.txt",
            dry_run=True, queue_root=self.queue, project_root=self.project,
            log_path=self.log, state_path=self.state_path,
        )

        copied = Path(result["spec_copy"])
        self.assertEqual(copied.parent, workdir)
        self.assertEqual(copied.read_text(encoding="utf-8"), spec.read_text(encoding="utf-8"))
        task_text = Path(result["task_file"]).read_text(encoding="utf-8")
        self.assertIn("code_only: true", task_text)
        self.assertIn("decomp: complete", task_text)
        self.assertIn("research_ref: {}".format(copied), task_text)
        # Assert correct queue format
        self.assertRegex(Path(result["task_file"]).name, r"^\d{8}-\d{4}-.*\.md$")
        self.assertTrue(task_text.startswith("# Task:"))
        self.assertIn("---", task_text)

    def test_health_records_result_for_each_registered_engine(self):
        self.make_runner("fcc")
        done = self.queue / "done"
        task_folder = done / "20261212-1200-test-task"
        task_folder.mkdir(parents=True)
        (task_folder / "20261212-1200-test-task.md").write_text(
            "# Task: Test task\nengine: fcc\ncode_only: true\n---\nbody\n", encoding="utf-8"
        )
        (task_folder / "summary.txt").write_text(
            "DONE 20261212-1200-test-task Test task\n", encoding="utf-8"
        )

        results = router.health_check(
            self.state, queue_root=self.queue, log_path=self.log,
            state_path=self.state_path,
        )

        self.assertEqual(len(results), len(self.state["engines"]))
        self.assertIn("fcc: result=live", results[1])
        self.assertTrue(self.state_path.is_file())
        self.assertEqual(
            self.state["engines"][1]["last_health_result"]["evidence"]["done"], 1
        )
        self.assertEqual(
            self.log.read_text(encoding="utf-8").count("HEALTH"),
            len(self.state["engines"]),
        )

    def test_verify_requires_nonempty_artifact(self):
        output = self.root / "empty.txt"
        output.write_text("", encoding="utf-8")
        passed, result = router.record_verification(
            self.state, output, log_path=self.log, state_path=self.state_path,
            queue_root=self.queue, project_root=self.project,
        )
        self.assertFalse(passed)
        self.assertEqual(result["result"], "falsedone")

        output.write_text("artifact\n", encoding="utf-8")
        passed, result = router.record_verification(
            self.state, output, log_path=self.log, state_path=self.state_path,
            queue_root=self.queue, project_root=self.project,
        )
        self.assertTrue(passed)
        self.assertEqual(result["result"], "verified")

    def test_queue_counts_include_inbox_and_running_task_folders(self):
        inbox = self.queue / "inbox"
        running = self.queue / "running"
        inbox.mkdir(parents=True)
        running.mkdir()
        (inbox / "task-one.task").write_text("task", encoding="utf-8")
        (running / "task-two").mkdir()

        counts = router._queue_counts(self.queue)

        self.assertEqual(counts["inbox"], 1)
        self.assertEqual(counts["running"], 1)
        self.assertEqual(counts["done"], 0)
        self.assertEqual(counts["failed"], 0)

    def test_status_page_shows_quota_usage_and_unknown_values_honestly(self):
        self.state["engines"][0]["used_today"] = 17
        self.state["engines"][0]["remaining_today"] = 23
        self.state["last_verification"] = {
            "timestamp": "2026-12-13T00:00:00+02:00",
            "result": "verified",
            "expected_artifact": "private-path-not-for-display.txt",
        }
        inbox = self.queue / "inbox"
        inbox.mkdir(parents=True)
        (inbox / "task.task").write_text("task", encoding="utf-8")
        page_path = self.project / "status.html"

        router.generate_page(
            self.state, page_path, queue_root=self.queue, log_path=self.log
        )
        page = page_path.read_text(encoding="utf-8")

        self.assertIn('<html lang="he" dir="rtl"', page)
        self.assertIn("בשימוש היום", page)
        self.assertIn("נותרו היום", page)
        self.assertIn(">17<", page)
        self.assertIn(">23<", page)
        self.assertIn("לא ידוע (לא מתועד)", page)
        self.assertIn("לא ידוע (לא דווח)", page)
        self.assertIn("Quota Router", page)
        self.assertIn("2026-12-13T00:00:00+02:00", page)
        self.assertNotIn("private-path-not-for-display.txt", page)
        self.assertIn("בתיבת נכנסות: 1", page)
        self.assertIn("localStorage.setItem('quota-router-theme'", page)
        self.assertIn('href="quota-router-hackathon.md"', page)
        self.assertIn('href="README.md"', page)

    def test_status_page_shows_unknown_queue_counts_when_queue_is_missing(self):
        page_path = self.project / "status.html"
        router.generate_page(
            self.state,
            page_path,
            queue_root=self.root / "missing-queue",
            log_path=self.log,
        )
        page = page_path.read_text(encoding="utf-8")

        self.assertIn("בתיבת נכנסות: לא ידוע", page)
        self.assertIn("בריצה: לא ידוע", page)

    def _prepare_build_engines(self):
        engines = router.engine_map(self.state)
        for name in ("copilot", "fcc", "antigravity-cloud"):
            self.make_runner(name)
            engines[name]["working_dir"] = str(self.root / (name + "-work"))
        spec = self.project / "build-spec.md"
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text("Build a local utility.\n", encoding="utf-8")
        return engines, spec

    def test_antigravity_cloud_preferred_for_build_when_both_windows_above_threshold(self):
        engines, spec = self._prepare_build_engines()
        cloud = engines["antigravity-cloud"]
        cloud["quota_windows"]["weekly"] = {"percent_remaining": 75, "refresh_in_hours": 96}
        cloud["quota_windows"]["five_hour"] = {"percent_remaining": 40, "refresh_in_hours": 2}

        result = router.route_task(
            self.state, spec, "build", self.root / "artifact.txt",
            queue_root=self.queue, project_root=self.project, log_path=self.log,
            state_path=self.state_path,
        )

        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["engine"], "antigravity-cloud")
        self.assertEqual(result["candidates"][0], "antigravity-cloud")
        self.assertIn("engine: antigravity-cloud", Path(result["task_file"]).read_text(encoding="utf-8"))

        # Exactly at the default 10% threshold in both windows is still usable.
        cloud["quota_windows"]["weekly"]["percent_remaining"] = 10
        cloud["quota_windows"]["five_hour"]["percent_remaining"] = 10
        at_threshold = router.route_task(
            self.state, spec, "build", self.root / "artifact2.txt",
            dry_run=True, queue_root=self.queue, project_root=self.project,
            log_path=self.log, state_path=self.state_path,
        )
        self.assertEqual(at_threshold["engine"], "antigravity-cloud")

    def test_antigravity_cloud_weekly_below_threshold_falls_back(self):
        engines, spec = self._prepare_build_engines()
        cloud = engines["antigravity-cloud"]
        cloud["quota_windows"]["weekly"] = {"percent_remaining": 9, "refresh_in_hours": 48}
        cloud["quota_windows"]["five_hour"] = {"percent_remaining": 85, "refresh_in_hours": 3}

        result = router.route_task(
            self.state, spec, "build", self.root / "artifact.txt",
            queue_root=self.queue, project_root=self.project, log_path=self.log,
            state_path=self.state_path,
        )

        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["engine"], "copilot")
        self.assertNotIn("antigravity-cloud", result["candidates"])

    def test_antigravity_cloud_five_hour_below_threshold_falls_back(self):
        engines, spec = self._prepare_build_engines()
        cloud = engines["antigravity-cloud"]
        cloud["quota_windows"]["weekly"] = {"percent_remaining": 85, "refresh_in_hours": 120}
        cloud["quota_windows"]["five_hour"] = {"percent_remaining": 5, "refresh_in_hours": 1}

        result = router.route_task(
            self.state, spec, "build", self.root / "artifact.txt",
            queue_root=self.queue, project_root=self.project, log_path=self.log,
            state_path=self.state_path,
        )

        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["engine"], "copilot")
        self.assertNotIn("antigravity-cloud", result["candidates"])

    def test_research_keeps_existing_behavior_unless_antigravity_cloud_is_only_option(self):
        engines, spec = self._prepare_build_engines()
        # With copilot and fcc also free, research keeps existing copilot priority.
        first = router.route_task(
            self.state, spec, "research", self.root / "findings1.md",
            dry_run=True, queue_root=self.queue, project_root=self.project,
            log_path=self.log, state_path=self.state_path,
        )
        self.assertEqual(first["engine"], "copilot")

        # When all other engines have no quota, research routes to antigravity-cloud.
        for name, engine in engines.items():
            if name != "antigravity-cloud":
                engine["quota_state"] = "zero"
        fallback = router.route_task(
            self.state, spec, "research", self.root / "findings2.md",
            dry_run=True, queue_root=self.queue, project_root=self.project,
            log_path=self.log, state_path=self.state_path,
        )
        self.assertEqual(fallback["engine"], "antigravity-cloud")

        # Simple tasks are not in antigravity-cloud's suitable_task_types.
        simple = router.route_task(
            self.state, spec, "simple", self.root / "simple.txt",
            dry_run=True, queue_root=self.queue, project_root=self.project,
            log_path=self.log, state_path=self.state_path,
        )
        self.assertEqual(simple["status"], "waiting")

    def test_old_engines_json_without_antigravity_cloud_still_loads(self):
        old_state = {
            "schema_version": 1,
            "engines": [
                {
                    "name": "copilot",
                    "suitable_task_types": ["build", "research", "simple"],
                    "quota_state": "free",
                    "used_today": None,
                    "remaining_today": None,
                    "known_reset_time": None,
                    "working_dir": str(self.root / "legacy-copilot"),
                    "runner_path": None,
                    "last_health_result": None,
                    "last_health_timestamp": None,
                    "last_run_result": None,
                },
                {
                    "name": "fcc",
                    "suitable_task_types": ["build", "research", "simple"],
                    "quota_state": "free",
                    "used_today": None,
                    "remaining_today": None,
                    "known_reset_time": None,
                    "working_dir": str(self.root / "legacy-fcc"),
                    "runner_path": None,
                    "last_health_result": None,
                    "last_health_timestamp": None,
                    "last_run_result": None,
                },
            ],
            "last_verification": None,
        }
        legacy_path = self.project / "legacy-engines.json"
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(json.dumps(old_state, indent=2), encoding="utf-8")

        loaded = router.load_state(legacy_path)
        self.assertEqual([e["name"] for e in loaded["engines"]], ["copilot", "fcc"])
        self.make_runner("copilot")
        spec = self.project / "legacy-spec.md"
        spec.write_text("Legacy build task.\n", encoding="utf-8")

        result = router.route_task(
            loaded, spec, "build", self.root / "legacy-out.txt",
            queue_root=self.queue, project_root=self.project, log_path=self.log,
            state_path=legacy_path,
        )
        self.assertEqual(result["engine"], "copilot")
        self.assertIn("copilot: quota=free", router.format_status(loaded))

    def test_status_and_health_show_both_windows_for_antigravity_cloud(self):
        engines = router.engine_map(self.state)
        cloud = engines["antigravity-cloud"]
        cloud["quota_windows"]["weekly"] = {"percent_remaining": 72, "refresh_in_hours": 110}
        cloud["quota_windows"]["five_hour"] = {"percent_remaining": 35, "refresh_in_hours": 3}
        self.make_runner("antigravity-cloud")

        health_lines = router.health_check(
            self.state, queue_root=self.queue, log_path=self.log,
            state_path=self.state_path,
        )
        cloud_health = next(line for line in health_lines if line.startswith("antigravity-cloud:"))
        self.assertIn("weekly=72% (refresh in 110h)", cloud_health)
        self.assertIn("five_hour=35% (refresh in 3h)", cloud_health)
        self.assertIn("min_threshold=10%", cloud_health)
        # Ensure agy does not match antigravity-cloud's runner file.
        self.assertIsNone(engines["agy"]["runner_path"])
        self.assertIsNotNone(engines["antigravity-cloud"]["runner_path"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            router.print_status(self.state)
        status_output = buf.getvalue()
        cloud_status = next(
            line for line in status_output.splitlines()
            if line.startswith("antigravity-cloud:")
        )
        self.assertIn("weekly=72% (refresh in 110h)", cloud_status)
        self.assertIn("five_hour=35% (refresh in 3h)", cloud_status)
        self.assertIn("min_threshold=10%", cloud_status)

        page_path = self.project / "status.html"
        router.generate_page(
            self.state, page_path, queue_root=self.queue, log_path=self.log
        )
        page = page_path.read_text(encoding="utf-8")
        self.assertIn("antigravity-cloud", page)
        self.assertIn("72% (refresh in 110h)", page)
        self.assertIn("35% (refresh in 3h)", page)

    def test_research_only_option_waits_when_antigravity_cloud_window_blocked(self):
        engines, spec = self._prepare_build_engines()
        for name, engine in engines.items():
            if name != "antigravity-cloud":
                engine["quota_state"] = "zero"
        cloud = engines["antigravity-cloud"]

        cloud["quota_windows"]["weekly"] = {"percent_remaining": 5, "refresh_in_hours": 48}
        cloud["quota_windows"]["five_hour"] = {"percent_remaining": 80, "refresh_in_hours": 3}
        weekly_blocked = router.route_task(
            self.state, spec, "research", self.root / "findings-weekly.md",
            dry_run=True, queue_root=self.queue, project_root=self.project,
            log_path=self.log, state_path=self.state_path,
        )
        self.assertEqual(weekly_blocked["status"], "waiting")

        cloud["quota_windows"]["weekly"] = {"percent_remaining": 80, "refresh_in_hours": 48}
        cloud["quota_windows"]["five_hour"] = {"percent_remaining": 5, "refresh_in_hours": 2}
        five_hour_blocked = router.route_task(
            self.state, spec, "research", self.root / "findings-5h.md",
            dry_run=True, queue_root=self.queue, project_root=self.project,
            log_path=self.log, state_path=self.state_path,
        )
        self.assertEqual(five_hour_blocked["status"], "waiting")

    def test_invalid_window_percents_and_refresh_hours_are_rejected_and_not_formatted_as_valid(self):
        engines, spec = self._prepare_build_engines()
        cloud = engines["antigravity-cloud"]

        for bad_pct in (101, 150, -5, float("inf"), float("-inf"), float("nan")):
            for window_name, other_name in (("weekly", "five_hour"), ("five_hour", "weekly")):
                cloud["quota_windows"][window_name] = {
                    "percent_remaining": bad_pct,
                    "refresh_in_hours": 4,
                }
                cloud["quota_windows"][other_name] = {
                    "percent_remaining": 80,
                    "refresh_in_hours": 4,
                }
                result = router.route_task(
                    self.state, spec, "build", self.root / "artifact.txt",
                    dry_run=True, queue_root=self.queue, project_root=self.project,
                    log_path=self.log, state_path=self.state_path,
                )
                self.assertEqual(result["engine"], "copilot")
                self.assertNotIn("antigravity-cloud", result["candidates"])

                status = router.format_status(self.state)
                cloud_line = next(
                    line for line in status.splitlines()
                    if line.startswith("antigravity-cloud:")
                )
                self.assertIn("{}=invalid (refresh in 4h)".format(window_name), cloud_line)
                self.assertNotIn("{}%".format(bad_pct), cloud_line)

        for bad_refresh in (-1, float("inf"), float("-inf"), float("nan")):
            cloud["quota_windows"]["weekly"] = {
                "percent_remaining": 5,
                "refresh_in_hours": bad_refresh,
            }
            cloud["quota_windows"]["five_hour"] = {
                "percent_remaining": 80,
                "refresh_in_hours": 2,
            }
            status = router.format_status(self.state)
            cloud_line = next(
                line for line in status.splitlines()
                if line.startswith("antigravity-cloud:")
            )
            self.assertIn("weekly=5% (refresh in invalid)", cloud_line)
            self.assertNotIn("{}h".format(bad_refresh), cloud_line)
            # Recheck time calculation must stay safe on non-finite/negative refresh hours.
            self.assertTrue(router._recheck_time(self.state))

    def test_invalid_threshold_falls_back_to_default_ten(self):
        engines, spec = self._prepare_build_engines()
        cloud = engines["antigravity-cloud"]

        for bad_threshold in (101, 150, -10, float("inf"), float("-inf"), float("nan"), "10", True):
            cloud["min_usable_percent"] = bad_threshold
            cloud["quota_windows"]["weekly"] = {"percent_remaining": 10, "refresh_in_hours": 100}
            cloud["quota_windows"]["five_hour"] = {"percent_remaining": 10, "refresh_in_hours": 2}
            at_default = router.route_task(
                self.state, spec, "build", self.root / "at-default.txt",
                dry_run=True, queue_root=self.queue, project_root=self.project,
                log_path=self.log, state_path=self.state_path,
            )
            self.assertEqual(at_default["engine"], "antigravity-cloud")

            cloud["quota_windows"]["weekly"]["percent_remaining"] = 9
            below_default = router.route_task(
                self.state, spec, "build", self.root / "below-default.txt",
                dry_run=True, queue_root=self.queue, project_root=self.project,
                log_path=self.log, state_path=self.state_path,
            )
            self.assertEqual(below_default["engine"], "copilot")

            status = router.format_status(self.state)
            cloud_line = next(
                line for line in status.splitlines()
                if line.startswith("antigravity-cloud:")
            )
            self.assertIn("min_threshold=10%", cloud_line)


if __name__ == "__main__":
    unittest.main()
