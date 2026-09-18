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
        job = _payload(
            await server.call_tool("get_job_status", {"job_id": job_id, "include_logs": True})
        )["job"]
        if job["status"] in statuses:
            return job
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"job stuck in {job['status']}: {job}")
        await asyncio.sleep(0.02)


@unittest.skipUnless(MCP_AVAILABLE, "mcp package is not installed")
class WaitingJobRestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_waiting_job_resumes_after_server_restart(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            fake.info = dict(BASE_INFO, live_status="post_live")
            common = dict(
                output_root=Path(root) / "downloads",
                job_db_path=Path(root) / "jobs.sqlite3",
                allow_local_urls=True,
                live_wait_timeout_seconds=10,
            )
            first = create_server(Policy(live_wait_interval_seconds=60, **common))
            start = _payload(
                await first.call_tool(
                    "start_download",
                    {
                        "url": "http://127.0.0.1/v",
                        "kind": "video",
                        "output_template": "%(id)s.%(ext)s",
                    },
                )
            )
            self.assertEqual(start["status"], "waiting")
            await asyncio.sleep(0.2)

            # "Restart": a fresh server process reading the same job DB.
            second = create_server(Policy(live_wait_interval_seconds=0.05, **common))
            job = _payload(
                await second.call_tool(
                    "get_job_status", {"job_id": start["job_id"], "include_logs": True}
                )
            )["job"]
            self.assertEqual(job["status"], "waiting", job)
            self.assertTrue(any("resum" in e["message"].lower() for e in job["logs"]), job["logs"])

            fake.info = dict(BASE_INFO, live_status="was_live")
            job = await _wait_for_status(second, start["job_id"], {"succeeded", "failed"})
            self.assertEqual(job["status"], "succeeded", job)
            self.assertTrue(job["files"])

    async def test_waiting_job_whose_request_no_longer_passes_policy_fails_on_restart(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            fake.info = dict(BASE_INFO, live_status="post_live")
            db = Path(root) / "jobs.sqlite3"
            first = create_server(
                Policy(
                    output_root=Path(root) / "downloads",
                    job_db_path=db,
                    allow_local_urls=True,
                    live_wait_interval_seconds=60,
                )
            )
            start = _payload(await first.call_tool("start_download", {"url": "http://127.0.0.1/v"}))
            await asyncio.sleep(0.2)

            # Restart with local URLs no longer allowed: the stored request is now invalid.
            second = create_server(
                Policy(output_root=Path(root) / "downloads", job_db_path=db, allow_local_urls=False)
            )
            job = _payload(await second.call_tool("get_job_status", {"job_id": start["job_id"]}))[
                "job"
            ]
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["error"]["code"], "POLICY_DENIED")


if __name__ == "__main__":
    unittest.main()
