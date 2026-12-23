import json
import unittest
from unittest.mock import patch

from loop import evidence, search_sources
from tools.test_conversations import ConversationFixture


class SearchSourceTests(ConversationFixture, unittest.TestCase):
    def test_structured_results_are_scoped_to_run_and_live_plugin_revision(self):
        _, thread = self.call("POST")
        ident = thread["id"]
        directory = self.sv._resolve_sid(ident)
        grant = dict(id="search", fingerprint="manifest", revision=3, remoteEnabled=True)
        output = dict(ok=True, pluginId="search", fingerprint="manifest", revision=3, tool="web_search",
                      result=dict(content=[{"type": "text", "text": "https://ignored.invalid"}],
                                  structuredContent=dict(sources=[
                                      dict(url="https://Example.org/rules#one", title="Rules"),
                                      dict(url="https://example.org/rules#two", title="Duplicate"),
                                      dict(url="https://user:secret@example.org", title="Credentials"),
                                      dict(url="file:///local.txt", title="Local file")])))
        rows = [dict(act="action", action_id=f"{index:032x}", tool="call_plugin_tool", role="executor",
                     run_id=run, state="completed", impact=evidence.impact(output))
                for index, run in enumerate(["first", "first", "second"], 1)]
        (directory / "events.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
        route = f"/{ident}/search-sources"
        with patch("loop.plugins.grants", return_value=[grant]):
            status, page = self.call("GET", route)
        self.assertEqual(status, 200, page)
        self.assertEqual({(item["runId"], item["url"]) for item in page["items"]},
                         {("first", "https://example.org/rules"), ("second", "https://example.org/rules")})
        self.assertEqual(len(page["items"]), 2)
        with patch("loop.plugins.grants", return_value=[dict(grant, revision=4)]):
            self.assertEqual(self.call("GET", route)[1]["items"], [])
