import unittest
from importlib.util import find_spec
from pathlib import Path

from ytdlp_mcp.policy import Policy
from ytdlp_mcp.server import create_server

MCP_AVAILABLE = find_spec("mcp") is not None


@unittest.skipUnless(MCP_AVAILABLE, "mcp package is not installed")
class AllowLiveParameterTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_tools_accept_allow_live(self):
        server = create_server(Policy(output_root=Path("/tmp/ytdlp-mcp-test")))
        tools = {tool.name: tool for tool in await server.list_tools()}
        for name in ("start_download", "download_audio", "preflight_download"):
            self.assertIn("allow_live", tools[name].inputSchema["properties"], name)


if __name__ == "__main__":
    unittest.main()
