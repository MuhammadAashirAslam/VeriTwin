# Connect VeriTwin to MCP clients

VeriTwin exposes local SaaS twin tools through MCP. This guide uses VeriTwin
0.2.0 and its stdio transport; no cloud API credentials or separate HTTP
server are required for these configurations.

## Prerequisites

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and use
Python 3.12 or newer. Verify the published package and CLI options:

```sh
uvx --from veritwin==0.2.0 veritwin version
uvx --from veritwin==0.2.0 veritwin mcp --stdio --help
```

Alternatively, install the package in an environment using Python 3.12+:

```sh
python -m pip install veritwin==0.2.0
veritwin version
veritwin mcp --stdio --help
```

The following examples pin the package when using `uvx`. To use an already
installed executable instead, choose the direct-binary alternative. Use only
one configuration per client. If the file already contains other servers,
merge the `veritwin` entry into the existing root object.

## VS Code

Create `.vscode/mcp.json` at the workspace root. VS Code's editor-managed
configuration uses the `servers` root key and `type: stdio`.

With uvx:

```json
{
  "servers": {
    "veritwin": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "veritwin==0.2.0", "veritwin", "mcp", "--stdio"]
    }
  }
}
```

With an installed binary:

```json
{
  "servers": {
    "veritwin": {
      "type": "stdio",
      "command": "veritwin",
      "args": ["mcp", "--stdio"]
    }
  }
}
```

Open the Command Palette, run **MCP: List Servers**, and start `veritwin`.
Approve the server if prompted and check its output if startup fails. The
[VS Code MCP configuration reference](https://code.visualstudio.com/docs/agents/reference/mcp-configuration)
explains the configuration fields.

## Cursor

Use `.cursor/mcp.json` for the current project or `~/.cursor/mcp.json` for
all projects. Cursor uses the `mcpServers` root key.

With uvx:

```json
{
  "mcpServers": {
    "veritwin": {
      "command": "uvx",
      "args": ["--from", "veritwin==0.2.0", "veritwin", "mcp", "--stdio"]
    }
  }
}
```

With an installed binary:

```json
{
  "mcpServers": {
    "veritwin": {
      "command": "veritwin",
      "args": ["mcp", "--stdio"]
    }
  }
}
```

Open Cursor's MCP settings, enable the server if necessary, and check that
its tools are listed. See the [Cursor MCP guide](https://cursor.com/guides/coding-agent-mcp).

## Claude Desktop

Open **Settings > Developer > Edit Config** or edit the configuration file
for your operating system:

| Platform | Configuration file |
| --- | --- |
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` |
| Linux | `~/.config/Claude/claude_desktop_config.json` (or the corresponding `Claude` directory under `XDG_CONFIG_HOME`) |

Use a Claude Desktop version that supports local MCP servers on your platform.
On Linux, availability and the exact configuration location depend on the
installed build. On Windows, packaged installations may use a redirected
configuration directory. Prefer **Edit Config** when available.
The root key is `mcpServers`.

With uvx:

```json
{
  "mcpServers": {
    "veritwin": {
      "command": "uvx",
      "args": ["--from", "veritwin==0.2.0", "veritwin", "mcp", "--stdio"]
    }
  }
}
```

With an installed binary:

```json
{
  "mcpServers": {
    "veritwin": {
      "command": "veritwin",
      "args": ["mcp", "--stdio"]
    }
  }
}
```

Save the file, fully quit Claude Desktop, and reopen it. Check the available
local tools before making a request. See the [MCP local server setup guide](https://modelcontextprotocol.io/docs/2026-07-28/develop/connect-local-servers).

## Choose a transport

| Transport | Endpoint or command | When to use |
| --- | --- | --- |
| stdio | `veritwin mcp --stdio` | A desktop or editor client starts the process and communicates over stdin/stdout. |
| Stateless Streamable HTTP (`2026-07-28`) | `http://127.0.0.1:8787/mcp` | A client supporting the newer stateless HTTP protocol connects to a running server. |
| Stateful Streamable HTTP (`2025-11-25`) | `http://127.0.0.1:8787/mcp-legacy` | A compatible older client needs the sessioned protocol. |

Start the HTTP server separately when using either HTTP endpoint:

```sh
veritwin up
```

The default bind address is loopback (`127.0.0.1`), port 8787. Both HTTP
routes and stdio operate on the twin SQLite tables; use the same explicit
DB path if you intend to inspect the same persisted state. For independent
sessions, use separate database and snapshot-store paths. Match the HTTP
endpoint to the protocol supported by the client; do not substitute a legacy
SSE-only configuration for Streamable HTTP.

## Troubleshooting

- **Command not found:** GUI applications may not inherit your terminal's
  PATH or activated Python environment. Run `command -v uvx` or
  `command -v veritwin` on macOS/Linux, or `where.exe uvx` or
  `where.exe veritwin` on Windows. Set `command` to the executable's full
  path if necessary (escape backslashes in JSON on Windows). Check the
  `--help` command in the terminal before restarting the client.
- **Unexpected or stale SQLite state:** The default DB is
  `.veritwin/state.db` relative to the server process's working directory.
  Default seeding is enabled; it does not imply a reset of existing data.
  Stop the relevant server processes before backing up or moving state.
  To test with a clean database without deleting existing data, select a
  new absolute DB path and snapshot-store directory using `--db` and
  `--store`. Do not delete an active database or its WAL/SHM files.
- **Wrong DB path:** Replace the example paths below with writable absolute
  paths appropriate to your OS. Create the parent directory if needed.
  Use the same paths in the client and any separately launched HTTP server
  when intentionally sharing state.

  ```sh
  veritwin mcp --stdio --db /absolute/path/state.db --store /absolute/path/snapshots
  ```

  For example, this is a Cursor or Claude Desktop configuration for a
  separate state directory (replace the paths before use):

  ```json
  {
    "mcpServers": {
      "veritwin": {
        "command": "uvx",
        "args": [
          "--from", "veritwin==0.2.0", "veritwin", "mcp", "--stdio",
          "--db", "/absolute/path/state.db",
          "--store", "/absolute/path/snapshots"
        ]
      }
    }
  }
  ```

- **No tools listed:** Check the client's MCP logs for startup errors,
  confirm that the correct root key is used, and restart the server after
  editing its configuration. A stdio process waiting for JSON-RPC input
  in a terminal is normal; stop it with Ctrl+C when finished. If the
  client cannot handle elicitation, keep the CLI's default `auto` mode
  rather than requiring elicitation.

## Verify the setup

After starting the server in a client, check that the VeriTwin tools are
listed. Try a read-only tool against default seed data before performing
mutations. This checks startup and tool discovery without modifying the
simulated SaaS state.
