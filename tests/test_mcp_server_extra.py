import asyncio
import json
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from fake_yt_dlp import BASE_INFO, fake_yt_dlp_module

from ytdlp_mcp.policy import Policy
from ytdlp_mcp.server import create_server

MCP_AVAILABLE = find_spec("mcp") is not None


def _payload(result):
    content, structured = result
    if structured is not None:
        return structured
    return json.loads(content[0].text)


async def _wait_for_status(server, job_id, statuses, timeout=3.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        job = _payload(await server.call_tool("get_job_status", {"job_id": job_id}))["job"]
        if job["status"] in statuses:
            return job
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"job stuck in {job['status']}: {job}")
        await asyncio.sleep(0.02)


@unittest.skipUnless(MCP_AVAILABLE, "mcp package is not installed")
class AllowLiveParameterTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_tools_accept_live_parameters(self):
        server = create_server(Policy(output_root=Path("/tmp/ytdlp-mcp-test")))
        tools = {tool.name: tool for tool in await server.list_tools()}
        for name in ("start_download", "download_audio", "preflight_download"):
            self.assertIn("allow_live", tools[name].inputSchema["properties"], name)
        for name in ("start_download", "download_audio"):
            self.assertIn("wait_for_vod", tools[name].inputSchema["properties"], name)


@unittest.skipUnless(MCP_AVAILABLE, "mcp package is not installed")
class LiveWaitFlowTests(unittest.IsolatedAsyncioTestCase):
    def _policy(self, root: str) -> Policy:
        return Policy(
            output_root=Path(root) / "downloads",
            job_db_path=Path(root) / "jobs.sqlite3",
            allow_local_urls=True,
            live_wait_interval_seconds=0.05,
            live_wait_timeout_seconds=10,
        )

    async def test_live_request_waits_then_downloads_when_vod_is_ready(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            fake.info = dict(BASE_INFO, live_status="post_live")
            server = create_server(self._policy(root))

            start = _payload(
                await server.call_tool(
                    "start_download",
                    {
                        "url": "http://127.0.0.1/v",
                        "kind": "video",
                        "output_template": "%(id)s.%(ext)s",
                    },
                )
            )
            self.assertTrue(start["ok"], start)
            self.assertEqual(start["status"], "waiting")

            await asyncio.sleep(0.2)
            job = _payload(await server.call_tool("get_job_status", {"job_id": start["job_id"]}))[
                "job"
            ]
            self.assertEqual(job["status"], "waiting")
            self.assertEqual(job["progress"]["status"], "waiting_for_vod")
            self.assertEqual(job["progress"]["live_status"], "post_live")

            fake.info = dict(BASE_INFO, live_status="was_live")
            job = await _wait_for_status(server, start["job_id"], {"succeeded", "failed"})
            self.assertEqual(job["status"], "succeeded", job)
            self.assertTrue(job["files"])

    async def test_wait_for_vod_false_fails_fast_with_live_not_ready(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            fake.info = dict(BASE_INFO, live_status="post_live")
            server = create_server(self._policy(root))

            start = _payload(
                await server.call_tool(
                    "start_download",
                    {"url": "http://127.0.0.1/v", "kind": "video", "wait_for_vod": False},
                )
            )
            self.assertTrue(start["ok"], start)
            job = await _wait_for_status(server, start["job_id"], {"succeeded", "failed"})
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["error"]["code"], "LIVE_NOT_READY")

    async def test_plain_video_skips_waiting(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            fake.info = dict(BASE_INFO)
            server = create_server(self._policy(root))

            start = _payload(
                await server.call_tool(
                    "start_download",
                    {
                        "url": "http://127.0.0.1/v",
                        "kind": "video",
                        "output_template": "%(id)s.%(ext)s",
                    },
                )
            )
            job = await _wait_for_status(server, start["job_id"], {"succeeded", "failed"})
            self.assertEqual(job["status"], "succeeded", job)


if __name__ == "__main__":
    unittest.main()
