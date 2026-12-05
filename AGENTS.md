# AGENTS.md

Home Assistant custom integration for PIK Comfort (ЖКХ). Domain: `pik_comfort`.
The integration is configured only through the UI (`config_flow.py`); there is no
YAML setup. The API contract and device layout are documented in `docs/api.md`.

## Setup and checks

- CI uses Python 3.14 and `pytest -q`; HA minimum is 2026.11.0 (`hacs.json`).
- Local suite: `.venv/bin/pytest -q` (or activate the venv first).
- Single test: `.venv/bin/pytest -q tests/test_init.py::test_name`.
- If the venv is missing:
  `python3 -m venv .venv && .venv/bin/pip install -r requirements_test.txt`.
- Only pytest is configured. There is no repo `ruff`, `mypy`, coverage or
  pre-commit target; do not invent one.
- Keep `pyproject.toml` test settings: `asyncio_mode = "auto"` and
  `addopts = "-p no:respx"` (Home Assistant installs its own httpx alias).

## Tests run against a fake cloud by default

- The default backend is an in-process aiohttp fake (`tests/fake_cloud.py`),
  driven by `tests/fixtures/*.json`. No network or real account is needed.
- Tests exercise real HTTP end to end; HTTP is not mocked with `respx`.
- Default fake credentials: phone `79990000000`, password `password`, token
  `test-token-not-a-secret`. Each phone gets separate account identifiers.
- Mutate `pik_cloud.account_data` / `dashboard_data` inside a test to create
  scenarios; fixtures are synthetic by design.
- `@pytest.mark.fake_cloud` and `@pytest.mark.real_cloud` select tests. Real
  mode needs `--pik-cloud=real` (or `PIK_COMFORT_CLOUD=real`) plus
  `PIK_COMFORT_PHONE` and `PIK_COMFORT_PASSWORD` (or `PIK_COMFORT_TOKEN`).
- Real-cloud tests perform live login and may issue a token. Negative auth
  tests are skipped unless `PIK_COMFORT_ALLOW_NEGATIVE=1`.
- `PIK_COMFORT_BASE_URL` overrides the default API base for local experiments;
  an explicit `base_url` stored in the config entry takes precedence.

## Architecture map

- `__init__.py` — entry setup/unload, config migration, services, device removal.
- `api.py` — HTTP client and all cloud models; per-section resilient parsing
  records failures instead of aborting the whole snapshot.
- `coordinator.py` — single-flight fetch + reconcile operation and fixed-cadence
  polling. A manual update joins a running update rather than issuing another.
- `_base.py` — entity base classes, platform registrars, reconciliation and
  `async_apply_entity_changes` (removals before additions).
- `sensor.py`, `binary_sensor.py` — discover entities from each fresh snapshot.
- `devices.py` — the only place that should construct device identifiers,
  device info, active-device sets and account registration.
- `issues.py` — Repairs issues. `units.py` — unit normalization.
- `runtime.py` — objects that live only while the entry is loaded.

## Non-obvious domain rules

- Config entry version is `8` (`PikComfortConfigFlow.VERSION`). Any change to
  entry data needs an `async_migrate_entry` migration and tests. One entry per
  phone: the phone number is the entry unique id.
- Each account has three devices: account (`{phone}|{account}`), premise
  (`{phone}|{account}|premise`) and building (`{phone}|{account}|building`).
  Entity unique ids are prefixed with `{phone}__`.
- Meter grouping uses `meter_type`, not `is_individual`: `2` is a common
  building meter (КПУ) and belongs to the building device; `1`, `3`, `4` belong
  to the premise device.
- Cloud timestamps have no offset and are `Europe/Moscow`. Use
  `_parse_cloud_datetime`; never let Home Assistant interpret them as server
  local time.
- A missing `info` snapshot skips entity reconciliation. An incomplete meter
  section is not authoritative for deletion: existing meters are retained so
  their entities, ids and history survive.
- Meter entities and tariff sensors are retained when they disappear from a
  successful response; they become unavailable and recover without duplicates.
  Tickets, last payment and last receipt entities are reconciled/removed.
- If a meter changes `meter_type`, existing meter entities must move between
  premise and building via `BasePikComfortMeterEntity.async_reconcile_device`
  without changing `entity_id`/`unique_id`. Both entity platforms call it.
- Non-fatal malformed or unconvertible data becomes an unavailable entity plus
  a Repairs issue. Never show a guessed unit scale and never fail the whole
  update for one bad meter/ticket/payment/receipt.
- Device removal: the account device is always protected; premise/building are
  protected only while `account.meters` still contains a meter of that category.
  Legacy `{phone}|{account}|meters|*` devices remain removable.
- `tests/test_invariants.py` pins public entity ids, unique ids, devices and
  service fields as literals. Treat a failure there as a user-visible breaking
  change, not as a snapshot to refresh automatically.

## Privacy

- Never commit real phone numbers, account numbers, addresses, names, tokens or
  other personal data. Fixtures and docs must stay synthetic.
- `DEBUG` API logs can contain tokens and personal data. Do not publish them.
- Passwords are used only to obtain a token and must not be stored; use the
  existing reauth/reconfigure/options flows.

## Repo conventions

- User-facing text and log messages are Russian; code and comments are English.
- Commits use Conventional Commits prefixes (`feat:`, `fix:`, `test:`, `docs:`,
  `chore:`). Preferred bug workflow: commit a failing regression test first,
  then the fix.
- README installation targets Home Assistant **Marketplace**, not HACS. The
  HACS workflow only validates packaging metadata.
- Update `docs/api.md` when API behavior, meter classification or device layout
  changes. When adding Repairs/UI strings, update `strings.json` and both
  `translations/en.json` and `translations/ru.json`.
- Releases, tags and release notes are manual; do not bump the manifest version
  or create a tag unless asked.
