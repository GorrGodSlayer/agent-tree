# Agent Tree

Agent Tree shows what the coding agents on your computers are doing, on one web page. It finds Claude Code sessions, their
subagents, and models running in Ollama, LM Studio, llama.cpp or vLLM. It also shows how busy each machine is.

![The tree with three machines, their resource use, Claude Code sessions and a local model](docs/screenshot.jpg)

One machine is the host and serves the page. The others report to it. For each agent you see the current action, plan step,
model, tokens written and elapsed time. Agents that are waiting for your answer are marked "Needs you", and selecting an
agent opens its task and activity log.

It needs Python 3.9 or newer and has no other dependencies. It reads Claude Code's files but never changes them, and nothing
leaves your own machines.

## Getting started

Clone or download this repository, then run this in its folder:

```
python agent_tree.py
```

Use `python3` on Linux and macOS. The first start asks a few questions and prints a link to the page. After that, the same
command starts it with your saved settings.

To add another machine, run `python agent_tree.py link` on the host. It prints the command to run on the other machine, which
also needs a copy of this repository.

Only the host accepts connections, so it is the only machine that may need a firewall rule. On Windows, `link` prints a
command that creates one for your local network. On Linux with `ufw`, use your own network's range:

```
sudo ufw allow from 192.168.0.0/24 to any port 8377 proto tcp
```

## Settings

Run `python agent_tree.py setup` to answer the questions again, or pass options. Options are saved for the next start:

```
python agent_tree.py host --name Studio --port 9000 --autostart
python agent_tree.py report http://192.168.1.20:9000 --key KEY --name Laptop
```

You can also edit `~/.agent-tree/settings.json` and restart.

| Option | In the file | Meaning |
| --- | --- | --- |
| `host` or `report URL` | `role`, `report_to` | Show the tree here, or report to the host at that address |
| `--name NAME` | `name` | Name of this machine in the tree |
| `--port PORT` | `port` | Port for the page, 8377 by default (host only) |
| `--key KEY` | `key`, `report_key` | On the host, your own key instead of a generated one. With `report`, the host's key |
| `--local-only` | `local_only` | Accept no other machines or devices. Undo with `--no-local-only` (host only) |
| `--hours HOURS` | `hours` | How long finished sessions stay listed, 12 by default |
| `--proxy PORT=URL` | `proxy` | Record conversations with a local model, see below |
| `--model-server URL` | `model_servers` | Also look for loaded models at this address |
| `--claude-dir FOLDER` | `claude_dirs` | Also read this Claude folder, besides `~/.claude` |
| `--no-gpu` | `gpu` | Don't read GPU use, see below. Undo with `--gpu` |
| `--autostart` | | Run in the background, now and after every restart |

To run several copies on one machine, give each its own settings folder with `--home FOLDER`.

## Local models

Loaded models appear on their own if the server uses its default port: 11434 for Ollama, 1234 for LM Studio, 8080 for
llama.cpp and 8000 for vLLM.

These servers don't reveal their conversations. To see those too, Agent Tree can sit between your agents and the model server.
Turn this on where the agents run:

```
python agent_tree.py host --proxy
```

Then point the agents at port 11435 instead of 11434. For Ollama's own tools, set `OLLAMA_HOST=http://127.0.0.1:11435`. For
OpenAI-compatible clients, use the base URL `http://127.0.0.1:11435/v1`.

For another server, give the port and address: `--proxy 1235=http://127.0.0.1:1234`. Repeat the option for several servers, and
use `--proxy off` to stop.

Requests and replies are passed on unchanged. A conversation is named after its first line, or after the `X-Agent-Name` header
if the agent sends one.

## Resources

Each machine shows its CPU, memory and GPU use, updated every few seconds. Values of 90% and above are highlighted. Select a
machine to see its last 5 minutes. Move along the charts, or use the arrow keys, to read earlier values.

| | CPU and memory | GPU use | GPU memory |
| --- | --- | --- | --- |
| Windows | Yes | NVIDIA | NVIDIA |
| Linux | Yes | NVIDIA, AMD | NVIDIA, AMD |
| macOS | Yes | Yes | Shared with the machine's memory |

NVIDIA cards are read with `nvidia-smi`, which comes with the driver. AMD cards need the `amdgpu` driver. Values that can't be
read are left out. With several GPUs, the tree shows them combined and the charts show each one.

Reading the GPU all the time can keep a laptop's graphics card from sleeping. If battery life matters, use `--no-gpu`.

## Security

Anyone with the key can read your agents' prompts, commands and replies. Reports are signed with the key, and the page shows
nothing until you sign in with it. To replace it, run `python agent_tree.py host --key NEW-KEY` and add the other machines again.

Plain `http://` traffic is not encrypted, so use it only on a network you trust. To connect machines over the internet, use a
VPN or put the host behind a reverse proxy with `https://`. Don't open the port on your router.

Common kinds of keys and passwords are hidden in the tree, but it can't recognize every secret. The settings folder contains
the key. Activity logs are kept in memory only.

## Troubleshooting

If a machine doesn't show up, stop any copy running in the background and run `python agent_tree.py` in a terminal. It prints
what is wrong.

- **Can't reach the host:** check that the host is running and its firewall allows the port. Its address may also have changed.
  Most routers can reserve a fixed address for it.
- **The key does not match:** run `link` on the host and use the command it prints.
- **The clocks differ:** correct the date and time on that machine.
- **Windows blocks the host:** if you once chose Cancel when Windows asked about Python and networks, delete the "python"
  entries under Windows Defender Firewall > Inbound Rules.

## Limitations

- Claude sessions in the cloud or in the phone app leave no files on your machines, so they don't appear.
- A permission prompt only shows as "Needs you" if Claude Code marks the session as waiting.
- Claude Code's files are undocumented and can change with any update. Entries that aren't recognized are skipped.

## Uninstalling

If you used `--autostart`, turn it off first:

- Windows: press Win+R, open `shell:startup` and delete "Agent Tree"
- Linux: `systemctl --user disable --now agent-tree`
- macOS: `launchctl unload -w ~/Library/LaunchAgents/agent-tree.plist`

Then delete this folder and `~/.agent-tree`.

## Development

Run the tests with `python -m unittest discover tests`. The code is in `agenttree/`:

- `transcript.py` and `claude.py` read Claude Code's sessions
- `models.py`, `recorder.py` and `proxy.py` handle local models
- `resources.py` measures CPU, memory and GPU use
- `host.py`, `reporter.py` and `web.py` connect the machines and serve the page in `web/`
- `cli.py`, `questions.py`, `settings.py` and `autostart.py` handle starting and setup

## License

[MIT](LICENSE). This project is not affiliated with Anthropic.
