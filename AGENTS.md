# AGENTS.md

Notes for coding agents (and people) working in this repo. User-facing docs are in `README.md`.

## Layout

| Path | What |
| --- | --- |
| `custom_components/pawport/api.py` | Cloud client: REST sign-in, GraphQL reads and door commands. |
| `custom_components/pawport/models.py` | Typed views of the `authDataGet` response and of the diagnostics queries (door health, tag firmware, tag rests). |
| `custom_components/pawport/coordinator.py` | 30s poll, diagnostics queries in the background, door commands and the quick polls after them, silent re-sign-in with a stored password. |
| `custom_components/pawport/entity.py` | Door, pet and tag base entities, and discovery of ones added later. |
| `custom_components/pawport/{switch,number,select}.py` | Door settings, each a description naming its `sendDoorCommand` command and argument. |
| `custom_components/pawport/cover.py` | The door flap: open holds it open (`force_open`), state from `doorActivityIndicator`, never `behavior`. |
| `custom_components/pawport/light.py` | The door's lights: one entity for on/off, brightness and color, sending up to three commands in one go. |
| `custom_components/pawport/config_flow.py` | Email, then the emailed code; the password is offered only when Pawport says the account has one. Reauth and reconfigure reuse the same steps. |
| `tests/conftest.py` | `FakePawport`, an in-memory cloud the tests run the real client against. |

## Rules

- `api.py` and `models.py` import nothing from Home Assistant. Keep it that way, so the client can move to a library unchanged.
- The API is unofficial. Command shapes, ranges and units come from how the Pawport app itself builds and renders them; note that source in a comment when adding one. The models treat every field as optional, so a missing key costs one entity, not the whole poll.
- Reads go through `PawportClient._read`, which leaves out a field the API answers as unknown and logs it, so a renamed field costs only what reads it. That covers only fields selected once in their query, not in `_PROTECTED_FIELDS`, and whose removal leaves every protected name still selected (`strip_is_safe`), so a list whose ID appears nowhere else (tags, schedules) can't go; a shared name (`name`, `firmwareVersion`, schedule times) still fails the read, since stripping it by name would hit other types too. A field left out raises a repair issue, and while `authDataGet` is missing any field nothing removes entities or devices. Read-only data that no existing entity needs goes in a query of its own in the coordinator's `_diagnostics`, not into `authDataGet`.
- Writes only for settings the Pawport app itself offers. A command's entity shows the value asked for until the cloud reports a change (`PawportEntity.async_command_expecting`); pass what the cloud reports now as `reported`.
- `doors[].cloudProtocol` holds the door's Matter setup code. Never keep it raw, log it, or put it in an attribute or the diagnostics download; take named fields only.
- Translations live only in `translations/en.json`, as literal text. Custom integrations don't get `strings.json` or `[%key:...]` references resolved.
- New behaviour comes with tests through `FakePawport`, not by mocking the client. Coverage floor is in `pyproject.toml`.
- `quality_scale.yaml` tracks the HA Integration Quality Scale. Update it when a rule's status changes.
- Reverse-engineering material (app dumps, captures) is never committed here.
- `manifest.json` keeps version `0.0.0`; the release workflow sets the real one from the pushed tag. Releases are immutable, so the workflow must create a release with its asset in one step, never publish first and upload after.
- Release notes are the annotated tag's message (`git tag -a vX.Y.Z -F notes.md --cleanup=verbatim`, which keeps markdown headings). The workflow puts them above GitHub's generated list, which only covers merged pull requests, and refuses a lightweight tag.

## Commands

```bash
scripts/setup     # uv sync
scripts/lint      # ruff format, ruff check --fix, mypy (strict)
scripts/test      # pytest with coverage
scripts/develop   # dev Home Assistant on :8123
```

Conventional commit messages (`feat:`, `fix:`, `docs:`, `test:`, `chore:`).
