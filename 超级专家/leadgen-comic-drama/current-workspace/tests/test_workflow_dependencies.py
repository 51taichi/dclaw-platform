import importlib.util
from pathlib import Path
import unittest


AGENT_DIR = Path(__file__).resolve().parents[1] / "agent"
spec = importlib.util.spec_from_file_location("workflow_dependencies", AGENT_DIR / "workflow.py")
workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workflow)


class WorkflowDependenciesTest(unittest.TestCase):
    def setUp(self):
        self.state = workflow.new_state({
            "installation_id": "installation-test",
            "user_id": "user-test",
            "session_id": "session-test",
        })
        self.state, _ = workflow.propose(self.state, "brief", "Brief")
        self.state, _ = workflow.propose(self.state, "script", "Script")

    def test_design_added_after_preview_invalidates_old_storyboard(self):
        self.state, _ = workflow.propose(self.state, "storyboard", "Preview", {"shots": []})
        self.state, _ = workflow.propose(self.state, "shot_requirements", "Prompts", {"shots": []})
        self.assertEqual(workflow.latest(self.state, "storyboard")["version"], "v1")
        self.state, _ = workflow.propose(self.state, "design", "Character and scene design")
        self.assertIsNone(workflow.latest(self.state, "storyboard"))
        self.assertIsNone(workflow.latest(self.state, "shot_requirements"))
        self.assertEqual(self.state["revisions"]["storyboard"][-1]["version"], "v1")

    def test_storyboard_using_current_design_remains_current(self):
        self.state, _ = workflow.propose(self.state, "design", "Character and scene design")
        self.state, _ = workflow.propose(self.state, "storyboard", "Storyboard", {"shots": []})
        self.assertEqual(workflow.latest(self.state, "storyboard")["based_on"]["design"], "v1")
        self.assertEqual(workflow.latest(self.state, "storyboard")["version"], "v1")
        self.state, _ = workflow.propose(self.state, "design", "Revised design")
        self.assertIsNone(workflow.latest(self.state, "storyboard"))


if __name__ == "__main__":
    unittest.main()
