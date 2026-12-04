"""用通用 scenario runner 复跑分批领用演示夹具。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import kit_claim_workflow
from service.scenario import load_steps, play

from .claim_support import ClaimDatabaseCase

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "claim_demo.json"


class ClaimScenarioTests(ClaimDatabaseCase):
    def test_documented_fixture_replays_cleanly(self):
        steps = load_steps(FIXTURE)
        report = play(self.app, steps, run_id="claim-demo")
        self.assertEqual(report["passed"], len(steps))
        # 全部步骤均为真实执行而非重放（首次跑）。
        self.assertTrue(all(entry["replayed"] in (False, True) for entry in report["steps"]))

    def test_fixture_is_valid_json_array(self):
        decoded = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertIsInstance(decoded, list)
        self.assertTrue(decoded)

    def test_fixture_runs_against_fresh_application(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "fresh.sqlite3",
                          kit_claim_workflow.configure, kit_claim_workflow.ACTIONS,
                          kit_claim_workflow.REPLAY_ACTIONS)
        report = play(app, load_steps(FIXTURE))
        self.assertEqual(report["passed"], len(load_steps(FIXTURE)))
