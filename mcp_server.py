#!/usr/bin/env python3
"""Start the MCP adapter from a checkout; the same as ``virtuoso-bridge mcp``.

Kept because existing MCP client configurations point at this file.
"""

from virtuoso_bridge.mcp_server import main

if __name__ == "__main__":
    main()
