---
name: citeck-actuator
description: "Inspect and diagnose Citeck ECOS microservices via Spring Boot Admin and Spring Boot Actuator: stand overview, health/info, CPU/JVM/DB load metrics, logfile tail and stack-trace search, runtime log level changes, env/configprops inspection, thread dumps, caches, scheduled tasks, mappings and auto-configuration conditions. Use when checking service health, reading logs, changing logger levels, inspecting env/properties, or troubleshooting performance and errors on any Citeck stand."
allowed-tools: >-
  AskUserQuestion,
  Read,
  mcp__plugin_citeck_citeck__list_profiles,
  mcp__plugin_citeck_citeck__reauthenticate,
  mcp__plugin_citeck_citeck__actuator_list_apps,
  mcp__plugin_citeck_citeck__actuator_health,
  mcp__plugin_citeck_citeck__actuator_metrics,
  mcp__plugin_citeck_citeck__actuator_env,
  mcp__plugin_citeck_citeck__actuator_logfile,
  mcp__plugin_citeck_citeck__actuator_loggers,
  mcp__plugin_citeck_citeck__actuator_set_logger,
  mcp__plugin_citeck_citeck__actuator_threaddump,
  mcp__plugin_citeck_citeck__actuator_inspect
---

## Client compatibility

In Pi, Citeck MCP tools are normally deferred: discover `mcp__citeck__<tool>`
with `tool_search` or the available codemode discovery before calling them.
Treat an application result with `ok: false` as failure even without MCP `isError`.

Shared by Claude Code, Codex and Pi. In Pi invoke as `/skill:citeck-actuator`.
- MCP tools are named without the client prefix.
- Resolve `${CLAUDE_SKILL_DIR}` as the directory containing this `SKILL.md`.
- User-question mechanism: `AskUserQuestion` in Claude Code; elsewhere the client's question
  tool, or ask in chat and wait for the answer.

# Citeck Spring Boot Actuator & Diagnostics

Inspect, monitor, and troubleshoot Citeck ECOS microservices through Spring Boot Admin
(`/gateway/eapps/admin`) and Spring Boot Actuator (`/management`), using the authenticated
Citeck MCP tools.

Read `${CLAUDE_SKILL_DIR}/references/actuator-reference.md` when you need details about
ECOS metrics, `admin_logs` enablement, property sanitizing rules, or multi-replica routing.

## Guardrails

1. **Explicit target stand**: Always verify which Citeck profile is being targeted (`list_profiles`).
   - If the user named a stand (e.g., `unirus-dev2`, `local`, `prod`), pass `profile: "<name>"`
     explicitly on every call instead of changing the shared active profile.
   - If the user did not name a stand and multiple profiles exist, state which profile you are
     about to query — or ask before doing anything mutating.
2. **Confirm before mutating log levels**: `actuator_set_logger` modifies live runtime logging.
   - Always show the target **profile, server URL, service (and replica scope), logger name,
     current level, and proposed level** and get explicit user confirmation before calling
     `actuator_set_logger` (especially for `DEBUG`/`TRACE` or `ROOT` on non-local stands).
   - After debugging with `DEBUG`/`TRACE`, remind the user (or offer immediately) to reset
     the logger with `level: "RESET"`.
3. **Never leak secrets**: Never print tokens or credentials. Actuator `/env` and `/configprops`
   mask secrets server-side (`******`); do not try to work around masking.
4. **Auth & permissions**: Actuator endpoints require `ADMIN` or `SYSTEM` authority.
   - On expired PKCE session: use `citeck_auth(profile=..., reauth=true)` in Pi or `reauthenticate`
     in Claude/Codex, then retry once.
   - On HTTP 403 with a valid login: inform the user that their account lacks `ADMIN`/`SYSTEM`
     authority on that stand.
5. **Always cite the target**: Include `profile` + `server` (and `instance_id` when relevant) in
   your summary so findings are unambiguous.

## Core Workflows

Choose the workflow matching the user's request (or combine them for incident triage).

### 1. Stand Overview & Health Check

When asked *"что на стенде?"*, *"какие сервисы работают?"*, *"проверь health"*:

1. Call `actuator_list_apps(profile=...)` (or `actuator_health(profile=...)` for a compact summary).
2. Present a concise table: **service**, **status**, **version**, **replicas**, **logfile enabled**.
3. For any service with status != `UP` (or for a specifically requested service), call
   `actuator_health(service="<name>", profile=...)` to inspect failing components (PostgreSQL,
   RabbitMQ, ZooKeeper, ConfigServer, Disk, liveness/readiness) and git/build `info`.

### 2. Service Load & Performance Triage

When asked *"почему тормозит X?"*, *"покажи нагрузку"*, *"что с памятью / CPU / потоками?"*:

1. Call `actuator_metrics(service="<name>", profile=...)` (snapshot mode) to inspect in one call:
   - Uptime, CPU (`process_pct`, `system_pct`, `load_average_1m`)
   - Heap & non-heap memory MB and `heap_usage_pct`
   - GC pause count / total time / max pause
   - Threads (`live`, `peak`, `daemon`)
   - HTTP server requests (`count`, `avg_ms`, `max_ms`)
   - HikariCP DB pool (`active`, `idle`, `pending`, `max`)
   - Disk free space and ECOS metrics (`ecos.jdbc.query`, `ecos.rabbitmq.consume`, `ecos.events.listener`)
2. If you need breakdowns by tag (e.g., slow URIs or 5xx responses), call:
   `actuator_metrics(service="<name>", metric_name="http.server.requests", tag="status:500", profile=...)`
   or search available metrics with `actuator_metrics(service="<name>", search="ecos.", profile=...)`.
3. If threads are high, CPU is spiked, or requests hang, call
   `actuator_threaddump(service="<name>", profile=...)` (or with `state="BLOCKED"` / `search="ru.citeck"`):
   - Report `state_counts`, any `deadlock_cycles`, and `BLOCKED` threads with their `lock_owner`.
   - Highlight active `RUNNABLE` threads spending time in `ru.citeck.*` or JDBC/HTTP calls.

### 3. Logs & Live Debugging (`logfile` + `loggers`)

When asked *"покажи логи X"*, *"найди ошибки в логах"*, *"включи DEBUG для пакета Y"*:

1. **Read logs**: Call `actuator_logfile(service="<name>", tail_kb=64, max_lines=200, profile=...)`.
   - To find errors with stack traces intact: pass `grep="ERROR|Exception"`.
   - Increase `tail_kb` (up to `1024`) only if the recent window does not cover the event.
   - If the service has multiple replicas (`total_instances > 1`), inspect `actuator_list_apps`
     and pass explicit `instance_id` for each replica you need to check.
   - If `actuator_logfile` returns HTTP 404: tell the user `admin_logs` Spring profile is not
     enabled on that service (see `${CLAUDE_SKILL_DIR}/references/actuator-reference.md` for how
     to enable it via `environments.profilesActive`).
2. **Inspect loggers**: Call `actuator_loggers(service="<name>", only_configured=True, profile=...)`
   to see explicitly overridden loggers, or `search="ru.citeck.ecos..."` to check a specific package.
3. **Change log level (mutating — confirm first)**:
   - Read the current level first via `actuator_loggers(service="<name>", logger_name="...", profile=...)`.
   - Ask the user for confirmation with target stand, service, replica scope (`all_instances`),
     logger name, current level, and target level.
   - After confirmation, call `actuator_set_logger(service="<name>", logger_name="...", level="DEBUG", all_instances=..., profile=...)`.
   - Once the user reproduces the issue and you inspect `actuator_logfile`, remind/offer to run
     `actuator_set_logger(..., level="RESET")`.

### 4. Effective Configuration & Env Inspection

When asked *"какое значение у свойства X?"*, *"какие профили активны?"*, *"проверь конфиг сервиса"*:

1. Exact lookup: `actuator_env(service="<name>", property_name="spring.profiles.active", profile=...)`.
2. Search across keys: `actuator_env(service="<name>", search="datasource|pool", profile=...)`.
3. Bound `@ConfigurationProperties` beans: `actuator_env(service="<name>", source="configprops", search="ecos.webapp", profile=...)`.
4. If `all_values_masked` is true, explain clearly that the service runs an older
   `ecos-webapp-lib-spring` (before `COREDEV-797` / `show-values: when-authorized`) so values
   are hidden as `******`, while property names, active profiles, and property source order are
   still visible.

### 5. Service Internals (`caches`, `scheduledtasks`, `mappings`, `conditions`)

Use `actuator_inspect(service="<name>", endpoint="...", search="...", profile=...)`:
- `scheduledtasks`: check registered cron/fixedDelay/fixedRate jobs and next/last execution.
- `caches`: list cache managers and caches.
- `mappings`: verify whether an HTTP endpoint path is registered and which handler serves it.
- `conditions`: diagnose why a Spring Boot auto-configuration matched or was skipped.
- `jhi-metrics`: inspect JHipster/Dropwizard counters and timers if needed.

### 6. Full Incident Triage Playbook

When the user reports an open-ended problem (*"что-то сломалось на unirus-dev2"*, *"падает eproc"*):

1. **Map the stand**: `actuator_health(profile=...)` — identify any `DOWN`/`OUT_OF_SERVICE` services.
2. **Focus on the suspect service**:
   - `actuator_health(service=..., profile=...)` (component health + build commit/version)
   - `actuator_metrics(service=..., profile=...)` (heap/GC/CPU/HikariCP/HTTP)
   - `actuator_logfile(service=..., grep="ERROR|WARN|Exception", tail_kb=128, profile=...)`
   - If slow/hung: `actuator_threaddump(service=..., profile=...)`
   - If config-related: `actuator_env(service=..., search=..., profile=...)`
3. **Synthesize a concise diagnostic report**:
   - Target stand & service (profile, server, version/commit, instance ID)
   - Observed symptoms & key metrics/errors (quote concrete numbers and log excerpts)
   - Probable root cause(s) grounded strictly in the collected data
   - Recommended next actions (e.g., enabling `DEBUG` on a specific package, increasing pool/heap, checking a failing dependency)
