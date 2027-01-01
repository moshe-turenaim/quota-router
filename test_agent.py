import unittest

import agent


class AgentHandleRequestTests(unittest.TestCase):
    def test_help(self):
        self.assertIn("Quota Router", agent.handle_request("help"))

    def test_routes_past_exhausted_engine(self):
        reply = agent.handle_request(
            "Route a build task: write a landing page. copilot is zero, fcc is free.")
        self.assertIn("Routed to: fcc", reply)
        self.assertIn("verification passed", reply)

    def test_falsedone_fails_over_and_verifies(self):
        reply = agent.handle_request(
            "Route a build task and simulate falsedone: copilot free, fcc free.")
        self.assertIn("caught as falsedone", reply)
        self.assertIn("Failed over automatically to: fcc", reply)
        self.assertIn("verification passed", reply)

    def test_no_free_engine_waits_honestly(self):
        reply = agent.handle_request(
            "Route a research task: compare prices. copilot zero, fcc zero, "
            "agy zero, ember zero, gemini zero.")
        self.assertIn("Waiting: no free suitable engine", reply)
        self.assertIn("Recheck at", reply)

    def test_embedded_hosted_path_matches(self):
        reply = agent.handle_request(
            "Route a build task and simulate falsedone: copilot free, fcc free.",
            use_router=False)
        self.assertIn("Failed over automatically to: fcc", reply)
        self.assertIn("verification passed", reply)

    def test_status(self):
        reply = agent.handle_request("status")
        self.assertIn("copilot: free", reply)
        self.assertIn("antigravity-cloud:", reply)
        self.assertIn("weekly", reply)
        self.assertIn("five_hour", reply)

    def test_antigravity_cloud_preferred_for_build_in_agent(self):
        prompt = "Route a build task: build a dashboard. copilot is free, antigravity-cloud is free."
        self.assertIn("Routed to: antigravity-cloud", agent.handle_request(prompt, use_router=True))
        self.assertIn("Routed to: antigravity-cloud", agent.handle_request(prompt, use_router=False))

    def test_antigravity_cloud_research_fallback_in_agent(self):
        both_free = "Route a research task: compare tools. copilot is free, antigravity-cloud is free."
        self.assertIn("Routed to: copilot", agent.handle_request(both_free, use_router=True))
        self.assertIn("Routed to: copilot", agent.handle_request(both_free, use_router=False))

        only_cloud = (
            "Route a research task: compare tools. copilot zero, fcc zero, "
            "antigravity-cloud free."
        )
        self.assertIn("Routed to: antigravity-cloud", agent.handle_request(only_cloud, use_router=True))
        self.assertIn("Routed to: antigravity-cloud", agent.handle_request(only_cloud, use_router=False))


if __name__ == "__main__":
    unittest.main()
