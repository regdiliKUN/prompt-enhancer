import http.client
import io
import json
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import patch

import server


def openai_delta(text, reason=None):
    choice = {"delta": {"content": text}, "finish_reason": reason}
    return "data: " + json.dumps({"choices": [choice]}) + "\n\n"


class StreamCompletionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadedHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.worker = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.worker.join()

    def check_stream(self, api, wire, text, error=None):
        # Exercise the same POST and SQLite history path as the UI, with an isolated model response.
        with tempfile.TemporaryDirectory() as data, patch.multiple(
            server, DATA_DIR=data, MIRROR_DIR=None,
            DB_PATH=str(pathlib.Path(data) / "history.db"),
            CONFIG_PATH=str(pathlib.Path(data) / "config.json"),
        ), patch.object(server, "local_open", return_value=io.BytesIO(wire.encode())):
            server.db_init()
            conn = http.client.HTTPConnection(*self.httpd.server_address, timeout=5)
            try:
                conn.request("POST", "/api/optimize", json.dumps({
                    "prompt": "写一段展览介绍", "model": "fixture", "api": api,
                }), {"Content-Type": "application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                blocks = response.read().decode().strip().split("\n\n")
            finally:
                conn.close()
            events = []
            for block in blocks:
                event, data_line = block.splitlines()
                events.append((event.removeprefix("event: "), json.loads(data_line.removeprefix("data: "))))
            self.assertEqual("".join(d["text"] for e, d in events if e == "delta"), text)
            history = server.history_search()
            if error:
                self.assertEqual(events[-1][0], "error")
                self.assertIn(error, events[-1][1]["message"])
                self.assertFalse(history)
            else:
                self.assertEqual(events[-1][0], "done")
                self.assertEqual(events[-1][1]["text"], text)
                self.assertEqual([row["result"] for row in history], [text])

    def test_success(self):
        for api, wire in [
            ("ollama", '{"response":"正文","done":true}\n'),
            ("openai", openai_delta("正文", "stop")),
            ("openai", openai_delta("正文") + "data: [DONE]\n\n"),
        ]:
            with self.subTest(api=api, wire=wire):
                self.check_stream(api, wire, "正文")

    def test_truncated_or_empty(self):
        for api, wire, text, error in [
            ("ollama", '{"response":"开头","done":true,"done_reason":"length"}', "开头", "最大长度"),
            ("openai", openai_delta("开头", "length") + "data: [DONE]\n\n", "开头", "最大长度"),
            ("ollama", '{"response":"开头","done":false}\n', "开头", "提前结束"),
            ("openai", openai_delta("开头"), "开头", "提前结束"),
            ("openai", 'data: [DONE]\n\n', "", "未返回提示词正文"),
            ("ollama", '{"response":" ","done":true}', " ", "未返回提示词正文"),
            ("openai", openai_delta("开头", "content_filter"), "开头", "content_filter"),
        ]:
            with self.subTest(api=api, wire=wire):
                self.check_stream(api, wire, text, error)
