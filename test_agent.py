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

    def test_agent_build_fallback_when_weekly_below_ten(self):
        prompts = (
            "Route a build task: build a tool. antigravity-cloud is free, weekly 5 percent, five_hour 94 percent, copilot is free.",
            "Route a build task: build a tool. antigravity-cloud is free, weekly 5%, five_hour 94%, copilot is free.",
        )
        for prompt in prompts:
            for use_router in (True, False):
                reply = agent.handle_request(prompt, use_router=use_router)
                self.assertIn("Routed to: copilot", reply)
                self.assertIn("weekly=5%", reply)
                self.assertIn("five_hour=94%", reply)
                self.assertIn("Eligible now: copilot, fcc", reply)

    def test_agent_build_fallback_when_five_hour_below_ten(self):
        prompts = (
            "Route a build task: build a tool. antigravity-cloud is free, weekly 94 percent, five_hour 5 percent, copilot is free.",
            "Route a build task: build a tool. antigravity-cloud is free, weekly 94%, five_hour 5%, copilot is free.",
        )
        for prompt in prompts:
            for use_router in (True, False):
                reply = agent.handle_request(prompt, use_router=use_router)
                self.assertIn("Routed to: copilot", reply)
                self.assertIn("weekly=94%", reply)
                self.assertIn("five_hour=5%", reply)
                self.assertIn("Eligible now: copilot, fcc", reply)

    def test_agent_build_preferred_at_exact_ten_and_ten(self):
        prompts = (
            "Route a build task: build a tool. antigravity-cloud is free, weekly 10 percent, five_hour 10 percent, copilot is free.",
            "Route a build task: build a tool. antigravity-cloud is free, weekly 10%, five_hour 10%, copilot is free.",
        )
        for prompt in prompts:
            for use_router in (True, False):
                reply = agent.handle_request(prompt, use_router=use_router)
                self.assertIn("Routed to: antigravity-cloud", reply)
                self.assertIn("weekly=10%", reply)
                self.assertIn("five_hour=10%", reply)

    def test_agent_research_only_option_waits_when_window_blocked(self):
        prompt = (
            "Route a research task: compare tools. copilot zero, fcc zero, "
            "antigravity-cloud free, weekly 94 percent, five_hour 5 percent."
        )
        for use_router in (True, False):
            reply = agent.handle_request(prompt, use_router=use_router)
            self.assertIn("Waiting: no free suitable engine", reply)
            self.assertIn("weekly=94%", reply)
            self.assertIn("five_hour=5%", reply)
            self.assertIn("Eligible now: none", reply)

    def test_agent_status_shows_parsed_percents_and_rejects_invalid_percent_above_100(self):
        status_reply = agent.handle_request(
            "status antigravity-cloud free, weekly 94 percent, five_hour 5 percent"
        )
        self.assertIn("weekly=94%, five_hour=5%", status_reply)
        self.assertNotIn("antigravity-cloud", status_reply.split("Eligible now:")[1].splitlines()[0])

        invalid_prompt = (
            "Route a build task: build a tool. antigravity-cloud is free, "
            "weekly 150%, five_hour 80%, copilot is free."
        )
        for use_router in (True, False):
            reply = agent.handle_request(invalid_prompt, use_router=use_router)
            self.assertIn("Routed to: copilot", reply)
            self.assertIn("weekly=invalid", reply)
            self.assertNotIn("150%", reply)


if __name__ == "__main__":
    unittest.main()
