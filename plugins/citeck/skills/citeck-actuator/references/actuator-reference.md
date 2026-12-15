# Citeck Spring Boot Actuator Reference

## Architecture & Routing

Citeck ECOS microservices based on `ecos-webapp-lib-spring` expose Spring Boot Actuator at
`management.endpoints.web.base-path: /management` and register with Spring Boot Admin (SBA)
inside `eapps`:

- **Discovery**: `GET /gateway/eapps/admin/applications` and `/gateway/eapps/admin/instances`
- **Instance-scoped proxy (preferred)**:
  `/gateway/eapps/admin/instances/{instanceId}/actuator/{endpoint}`
  - Deterministically targets one replica/pod in multi-replica Kubernetes deployments.
  - Requires `Accept: application/vnd.spring-boot.actuator.v3+json, application/json, */*`
    for JSON endpoints (plain `application/json` causes SBA to return an empty
    `propertySources` list on `/env`).
- **Direct gateway fallback**:
  `/gateway/{service}/management/{endpoint}` (or `/gateway/management/{endpoint}` for `gateway`).
  Used automatically if SBA is unavailable.

## Enabling `logfile` (`admin_logs` Spring Profile)

By default, `logfile` is exposed in `management.endpoints.web.exposure.include`, but the file
appender and endpoint activation are gated on the **`admin_logs`** Spring profile (defined in
`ecos-webapp-lib-spring`):

- `ecos/props/bootstrap-admin_logs.yml`:
  - `logging.file.name: ${java.io.tmpdir}/spring.log`
  - `management.endpoint.logfile.enabled: true`
- `ecos/logback-base.xml` (`<springProfile name="admin_logs">`):
  - Enables `RollingFileAppender` + non-blocking `AsyncAppender` (`ASYNC_FILE`)
  - Rolling limits: `maxFileSize: 5MB`, `maxHistory: 3`, `totalSizeCap: 20MB`

In Helm releases (`values.yaml` with `ecos-helm`), enable it per Spring microservice via:

```yaml
EcosModelApp:
  environments:
    profilesActive: 'prod,admin_logs'
```

(`ecos.springProfiles` appends `,k8s` automatically; `tls` is appended when TLS is enabled.)

## Property Values & Secret Sanitizing (`COREDEV-797`)

In `ecos-webapp-lib-spring` (since commit `2fceb973` / 3.40.2+):

- `management.endpoint.env.show-values: when-authorized`
- `management.endpoint.configprops.show-values: when-authorized`
- `EcosActuatorSanitizingAutoConfiguration` registers `EcosActuatorSanitizingFunction`, which
  masks values as `******` when:
  - Key matches `password`, `passwd`, `pwd`, `secret`, `token`, `credential`, `private-key`,
    `api-key`, `access-key`, `signing-key`, `encryption-key`, `authorization`, `cookie`, or
    aggregate keys (`SPRING_APPLICATION_JSON`, `VCAP_SERVICES`, `JAVA_OPTS`, `JAVA_TOOL_OPTIONS`,
    `JDK_JAVA_OPTIONS`, `JAVA_OPTIONS`, `sun.java.command`), or custom patterns under
    `ecos.webapp.management.sanitizing.additional-key-patterns`.
  - Value contains URL userinfo (`://user:pass@`), secret assignments (`password=...`), PEM
    private keys, or `Bearer`/`Basic` auth headers.

Services running an older `ecos-webapp-lib-spring` still mask all `/env` values as `******`
until their dependency is updated and the service is restarted.

## Useful Metrics for Citeck Triage

| Area | Metric names | Helpful tags / signals |
| --- | --- | --- |
| Heap / Memory | `jvm.memory.used`, `jvm.memory.max`, `jvm.memory.committed` | `area:heap`, `area:nonheap`, `id:...` — >85% heap + growing GC indicates pressure |
| GC | `jvm.gc.pause`, `jvm.gc.live.data.size` | High `MAX` (>500ms) or frequent pauses explain latency spikes |
| CPU | `process.cpu.usage`, `system.cpu.usage`, `system.load.average.1m` | Values in `[0.0, 1.0]` (rendered as `%` in snapshot) |
| Threads | `jvm.threads.live`, `jvm.threads.peak`, `jvm.threads.states` | Pair with `actuator_threaddump(state="BLOCKED")` |
| HTTP | `http.server.requests`, `http.client.requests` | Filter by `uri:...`, `status:500`, `outcome:SERVER_ERROR` |
| DB Pool | `jdbc.connections.active`, `idle`, `max`, `min`, `hikaricp.connections.*` | `pending > 0` or `active == max` indicates DB pool exhaustion |
| ECOS | `ecos.jdbc.query`, `ecos.jdbc.update`, `ecos.jdbc.commit`, `ecos.rabbitmq.consume`, `ecos.events.listener`, `ecos.perms.check`, `ecos.data.dbds.query` | Identify slow ECOS subsystems without full tracing |

## Common Citeck Logger Prefixes

- `ru.citeck.ecos.records3` — Records API queries/mutations
- `ru.citeck.ecos.model` — `emodel` types, permissions, workspaces, records
- `ru.citeck.ecos.process` — `eproc` BPMN/CMMN/DMN engine
- `ru.citeck.ecos.apps` — `eapps` artifact deployment & watchers
- `ru.citeck.ecos.events2` — RabbitMQ / event bus
- `ru.citeck.ecos.txn` — distributed transactions
- `ru.citeck.ecos.webapp` — web client/server, auth, JWT
- `org.springframework.security` — auth / 401 / 403 troubleshooting
- `org.hibernate.SQL` — generated SQL statements (use sparingly, reset immediately)
