# zotero-mcp

An [MCP](https://modelcontextprotocol.io) server for the [Zotero](https://www.zotero.org) Web API. Lets any MCP-compatible client (Claude Code, Claude Desktop, etc.) search, add, update, move, and delete items in your Zotero library — including full metadata fetch from PubMed and CrossRef, deduplication against BibTeX exports, and Better BibTeX citekey lookup.

> **Disclaimer**: This is an independent, third-party project. It is not affiliated with, endorsed by, or sponsored by the Corporation for Digital Scholarship. *Zotero* is a registered trademark of the Corporation for Digital Scholarship and is used here in a nominative sense to describe what this software interfaces with.

## What it does

14 MCP tools covering the Zotero Web API:

**Read**
- `search_items` — free-text search (title, creator, tags, full-text)
- `get_item` — fetch a single item by key
- `get_children` — list attachments and notes for an item
- `list_collections` — list top-level or sub-collections
- `get_collection_items` — list items in a collection

**Write**
- `add_paper` — add by PMID or DOI; fetches real metadata (no LLM-generated abstracts), dedups against BibTeX and Zotero
- `add_webpage` — add web pages or newspaper articles by URL
- `update_item` — patch any item fields (tags, collections, abstract, etc.)
- `move_attachment` — reparent an attachment (preprint→publication merge)
- `delete_item` — move to trash (recoverable)
- `add_to_collection` — add an item to a collection
- `create_child_note` — attach a note to an item
- `attach_file` — upload a local PDF or other file to Zotero cloud storage
- `create_collection` — create a new collection
- `delete_collection` — delete a collection (items are not deleted)

All read and write tools accept an optional `group_id` argument to operate on group libraries instead of My Library.

## Install

```bash
pip install git+https://github.com/ppavlidis/zotero-mcp
```

Requires Python 3.10+.

## Configure credentials

You need a Zotero Web API key (read+write) and your numeric user ID. Get both from <https://www.zotero.org/settings/keys>.

The server reads `ZOTERO_API_KEY` and `ZOTERO_USER_ID` from the environment, with these fallbacks (in order):

1. **Already-set environment variables** (no-op).
2. **macOS Keychain** — recommended on macOS:
   ```bash
   security add-generic-password -a "$USER" -s ZOTERO_API_KEY -w "your-key"
   security add-generic-password -a "$USER" -s ZOTERO_USER_ID -w "1234567"
   ```
3. **`.env` file** — `~/.vault-env` or `$VAULT_PATH/.env`:
   ```
   ZOTERO_API_KEY=your-key
   ZOTERO_USER_ID=1234567
   ```
   `chmod 600 ~/.vault-env`.
4. **Windows Credential Manager** via the `keyring` library (install with `pip install zotero-mcp[windows]`):
   ```python
   import keyring
   keyring.set_password("vault-automation", "ZOTERO_API_KEY", "your-key")
   keyring.set_password("vault-automation", "ZOTERO_USER_ID", "1234567")
   ```

## Use with Claude Code

Add to your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "zotero": {
      "command": "zotero-mcp"
    }
  }
}
```

If your credentials are in macOS Keychain and the `zotero-mcp` script can't see them (depends on how the parent process spawns), wrap the command:

```json
{
  "mcpServers": {
    "zotero": {
      "command": "bash",
      "args": ["-c", "export ZOTERO_API_KEY=$(security find-generic-password -s ZOTERO_API_KEY -w 2>/dev/null) && export ZOTERO_USER_ID=$(security find-generic-password -s ZOTERO_USER_ID -w 2>/dev/null) && exec zotero-mcp"]
    }
  }
}
```

## Use with Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or `%APPDATA%\Claude\claude_desktop_config.json` (Windows):

```json
{
  "mcpServers": {
    "zotero": {
      "command": "zotero-mcp",
      "env": {
        "ZOTERO_API_KEY": "your-key",
        "ZOTERO_USER_ID": "1234567"
      }
    }
  }
}
```

Restart Claude Desktop after editing.

## Better BibTeX integration

If [Better BibTeX](https://retorque.re/zotero-better-bibtex/) is running in Zotero, `add_paper` will look up the citekey for newly created items via Better BibTeX's local JSON-RPC endpoint (`http://localhost:23119`). The citekey is returned in the tool result so you can immediately use `[@citekey]` in notes.

`add_paper` also dedups against any `*.bib` files in `~/Zotero/`. If you use Better BibTeX's "Automatic export" feature to keep a `.bib` export current, dedup will catch papers you've already added.

## Group libraries

All tools take an optional `group_id` argument. Find a group ID by visiting `https://www.zotero.org/groups/<group-name>` and copying the numeric ID from the URL of any item.

```python
search_items(query="GWAS", group_id="13293")
```

Write operations require that your API key has write access to that group.

## Debugging

The server runs on stdio. To check it starts cleanly:

```bash
ZOTERO_API_KEY=... ZOTERO_USER_ID=... zotero-mcp
```

Then send `Ctrl+D` to close stdin. Errors surface immediately. Common issues:

- **`ZOTERO_API_KEY and ZOTERO_USER_ID must be set`** — credentials missing. Check the configure step above.
- **`mcp` import fails** — Python <3.10 (use `python3.10+`) or missing dep (`pip install mcp`).
- **Better BibTeX citekey lookup hangs** — Zotero isn't running, or BBT isn't installed. The lookup retries 3× with backoff and returns an empty citekey; not fatal.

## Development

```bash
git clone https://github.com/ppavlidis/zotero-mcp
cd zotero-mcp
pip install -e .
```

The package is two files: `zotero_mcp/server.py` (the MCP server, ~1300 lines) and `zotero_mcp/credentials.py` (the credential loader). No test suite yet — contributions welcome.

## Origin

Extracted from [lit-assistant](https://github.com/ppavlidis/lit-assistant), an Obsidian + Zotero + Claude Code research workflow framework. lit-assistant uses zotero-mcp alongside [biolit](https://github.com/rachadele/biolit) (literature screening) and a set of Claude Code skills for deep dives, citation cleanup, systematic reviews, and source audits. If you're building a research workflow around Claude Code, take a look — the patterns there may be more useful than this server in isolation.

The server itself is generic and isn't tied to any particular vault structure or research domain.

## License

MIT — see [LICENSE](LICENSE).
