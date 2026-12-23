# GluoMem plugins

[Pair Pi or OpenCode with a private task](coding-hosts.md). Both clients use the
official GluoMem coding reader over stdio. No prompt capture or company access is
available through this integration.

[Ask one private KVARK question](coding-hosts.md#ask-one-question-from-a-private-terminal)
in a separate, temporary Pi or OpenCode session on macOS. The owner reviews
the excerpt before a model receives it. The standard plugin stays local.

## Pause all plugin memory

Create an empty file named `disabled` inside `~/.gluomem` (or the absolute
`GLUOMEM_HOME` used by these clients). This blocks subsequent tool calls, prompt
recall, capture and outbox delivery, including for already connected servers.
Alternatively launch the host with `GLUOMEM_DISABLED=1`. Reconnect after resuming.
Pausing leaves existing data and pending entries intact. It cannot recall data
already sent or cancel operations in flight.

## Legacy hooks and general MCP

Claude Code, Codex and Antigravity templates are under `plugins/`. In a private
copy replace `/ABSOLUTE/PATH/TO/gluomem-plugins` with this checkout's absolute
path. Quote paths containing spaces in hook commands. Use Python 3.10 or later.

* The general bridge needs a dedicated `GLUOMEM_LOCAL_KEY`. Only
  `http://127.0.0.1:PORT` is accepted for `GLUOMEM_LOCAL_URL` (default port 8766).
  Never supply an owner key. The default principal is `owner`, configurable
  with `GLUOMEM_PRINCIPAL`. The space is local/personal across projects.
* Prompts and assistant turns stay out of automatic memory by default.
  `GLUOMEM_PROMPT_RECALL=1` enables prompt lookup and `GLUOMEM_CAPTURE=1` queues
  explicitly labeled assistant messages for review in a local SQLite outbox.
  A Stop event containing only a prompt or generic content is ignored. On POSIX,
  opening the outbox tightens legacy file permissions. Use a dedicated owner-only
  directory and restrict its ACL on Windows. Secret filtering is best
  effort. Use these options only with suitable data in a trusted profile.
  `python3 shared/gluomem_hook.py flush` sends pending local entries for that principal.
* Repository names, Git origins and old folder rules never grant access. Both
  `auto` and `local` select local memory. Status checks only the local service.
  A company lookup requires a separate trusted profile with
  `GLUOMEM_ALLOW_COMPANY=1`, a dedicated `GLUOMEM_COMPANY_KEY`, an HTTPS origin
  in `GLUOMEM_COMPANY_URL` and an explicit `memory_recall(target="company", ...)`.
  In that profile the model can send a query to the company service. Keep it
  separate from private conversations. Local writes submit a proposal for
  owner review. Mixed lookup and company publication are
  disabled. Legacy company queue entries stay on hold for owner review outside
  these plugins.

Run `python3 -m pytest tests/test_plugins.py -q` for isolated bridge tests.
