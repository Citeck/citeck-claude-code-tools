"""Unit tests for plugins/citeck/lib/actuator_api.py."""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib import actuator_api, config


class _FakeResponse:
    def __init__(self, body: bytes | str | dict | list, status: int = 200, headers: dict | None = None):
        if isinstance(body, (dict, list)):
            self._raw = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            self._raw = body.encode("utf-8")
        else:
            self._raw = body
        self.status = status
        msg = Message()
        for k, v in (headers or {}).items():
            msg[k] = v
        self.headers = msg
        self._stream = io.BytesIO(self._raw)

    def read(self, amt: int | None = None) -> bytes:
        return self._stream.read() if amt is None else self._stream.read(amt)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_error(url: str, code: int, reason: str, body: str | dict = "") -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body.encode("utf-8")
    return urllib.error.HTTPError(url, code, reason, Message(), io.BytesIO(raw))


SBA_APPS_FIXTURE = [
    {
        "name": "emodel",
        "status": "UP",
        "buildVersion": "2.45.0",
        "instances": [
            {
                "id": "inst-emodel-1",
                "statusInfo": {"status": "UP"},
                "registration": {
                    "name": "emodel",
                    "managementUrl": "http://10.0.0.1:8094/management",
                    "serviceUrl": "http://10.0.0.1:8094/",
                },
                "endpoints": [{"id": "health"}, {"id": "env"}, {"id": "loggers"}, {"id": "logfile"}],
            },
            {
                "id": "inst-emodel-2",
                "statusInfo": {"status": "UP"},
                "registration": {
                    "name": "emodel",
                    "managementUrl": "http://10.0.0.2:8094/management",
                },
                "endpoints": [{"id": "health"}, {"id": "loggers"}],
            },
        ],
    },
    {
        "name": "citeck-uni",
        "status": "DOWN",
        "buildVersion": "0.2.1",
        "instances": [
            {
                "id": "inst-uni-1",
                "statusInfo": {"status": "DOWN"},
                "registration": {"name": "citeck-uni", "managementUrl": "http://10.0.0.3:8188/management"},
                "endpoints": [{"id": "health"}, {"id": "env"}],
            }
        ],
    },
]


class TestActuatorApi(unittest.TestCase):
    def setUp(self):
        self.config_dir = tempfile.mkdtemp()
        config.save_credentials(
            profile="dev",
            url="https://dev.example.com",
            username="admin",
            password="secret",
            auth_method="basic",
            config_dir=self.config_dir,
        )

    def tearDown(self):
        shutil.rmtree(self.config_dir, ignore_errors=True)

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_list_applications(self, mock_urlopen):
        mock_urlopen.return_value = _FakeResponse(SBA_APPS_FIXTURE)
        res = actuator_api.list_applications(profile="dev", config_dir=self.config_dir)
        self.assertEqual(res["profile"], "dev")
        self.assertEqual(res["server"], "https://dev.example.com")
        self.assertEqual(res["count"], 2)
        # Sorted alphabetically by name
        self.assertEqual([a["name"] for a in res["applications"]], ["citeck-uni", "emodel"])
        emodel = res["applications"][1]
        self.assertEqual(emodel["instance_count"], 2)
        self.assertTrue(emodel["has_logfile"])
        self.assertFalse(res["applications"][0]["has_logfile"])

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_get_health_stand_summary(self, mock_urlopen):
        mock_urlopen.return_value = _FakeResponse(SBA_APPS_FIXTURE)
        res = actuator_api.get_health(profile="dev", config_dir=self.config_dir)
        self.assertEqual(res["scope"], "stand")
        self.assertEqual(res["overall_status"], "DEGRADED")
        self.assertEqual(res["total_services"], 2)
        self.assertEqual(res["up_services"], 1)
        self.assertEqual(len(res["unhealthy_services"]), 1)
        self.assertEqual(res["unhealthy_services"][0]["name"], "citeck-uni")

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_get_health_503_down_unwraps_sba_shape(self, mock_urlopen):
        sba_wrapped_down = {
            "status": "DOWN",
            "details": {
                "groups": ["liveness", "readiness"],
                "components": {
                    "details": {
                        "db": {"status": "DOWN", "details": {"details": {"error": "Connection refused"}}},
                        "ping": {"status": "UP"},
                    }
                },
            },
        }
        info_payload = {"git": {"branch": "develop"}, "build": {"version": "0.2.1"}}

        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/health"):
                raise _http_error(url, 503, "Service Unavailable", sba_wrapped_down)
            if url.endswith("/actuator/info"):
                return _FakeResponse(info_payload)
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        res = actuator_api.get_health(service="citeck-uni", profile="dev", config_dir=self.config_dir)
        self.assertEqual(res["http_status"], 503)
        self.assertEqual(res["status"], "DOWN")
        self.assertEqual(res["instance_id"], "inst-uni-1")
        self.assertEqual(res["unhealthy_components"][0]["component"], "db")
        self.assertEqual(res["unhealthy_components"][0]["details"]["error"], "Connection refused")
        self.assertEqual(res["info"]["build"]["version"], "0.2.1")

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_direct_gateway_fallback_when_sba_down(self, mock_urlopen):
        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                raise _http_error(url, 502, "Bad Gateway", "eapps down")
            if url.endswith("/gateway/emodel/management/health"):
                return _FakeResponse({"status": "UP", "components": {"ping": {"status": "UP"}}})
            if url.endswith("/gateway/emodel/management/info"):
                return _FakeResponse({"build": {"artifact": "ecos-model"}})
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        res = actuator_api.get_health(service="emodel", profile="dev", config_dir=self.config_dir)
        self.assertEqual(res["route"], "gateway-direct")
        self.assertIsNone(res["instance_id"])
        self.assertEqual(res["status"], "UP")

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_get_env_sends_v3_accept_and_detects_all_masked(self, mock_urlopen):
        seen_accept = []

        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/env"):
                seen_accept.append(req.get_header("Accept"))
                return _FakeResponse({
                    "activeProfiles": ["prod", "k8s"],
                    "defaultProfiles": ["dev"],
                    "propertySources": [
                        {
                            "name": "override",
                            "properties": {
                                "spring.datasource.url": {"value": "******"},
                                "spring.profiles.active": {"value": "******"},
                            },
                        }
                    ],
                })
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        res = actuator_api.get_env(service="emodel", search="datasource", profile="dev", config_dir=self.config_dir)
        self.assertTrue(any("application/vnd.spring-boot.actuator.v3+json" in a for a in seen_accept))
        self.assertTrue(res["all_values_masked"])
        self.assertIn("values_masked_hint", res)
        self.assertEqual(res["total_matches"], 1)
        self.assertEqual(res["properties"][0]["key"], "spring.datasource.url")

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_get_env_exact_property_and_configprops(self, mock_urlopen):
        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/env/spring.profiles.active"):
                return _FakeResponse({
                    "property": {"source": "ecosEnvironmentProps", "value": "prod,admin_logs,k8s"},
                    "activeProfiles": ["prod", "admin_logs", "k8s"],
                    "defaultProfiles": ["dev"],
                    "propertySources": [
                        {"name": "emptySource"},
                        {"name": "ecosEnvironmentProps", "property": {"value": "prod,admin_logs,k8s"}},
                    ],
                })
            if url.endswith("/actuator/configprops"):
                return _FakeResponse({
                    "contexts": {
                        "app": {
                            "beans": {
                                "sanitizingProps": {
                                    "prefix": "ecos.webapp.management.sanitizing",
                                    "properties": {"additionalKeyPatterns": ["*custom*"]},
                                },
                                "otherBean": {
                                    "prefix": "other.prefix",
                                    "properties": {"foo": "bar"},
                                },
                            }
                        }
                    }
                })
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        env_res = actuator_api.get_env(
            service="emodel", property_name="spring.profiles.active", profile="dev", config_dir=self.config_dir
        )
        self.assertTrue(env_res["found"])
        self.assertEqual(env_res["property"]["value"], "prod,admin_logs,k8s")
        self.assertEqual(len(env_res["matching_sources"]), 1)
        self.assertNotIn("masked_hint", env_res)

        cp_res = actuator_api.get_env(
            service="emodel", source="configprops", search="sanitizing", profile="dev", config_dir=self.config_dir
        )
        self.assertEqual(cp_res["total_matching_beans"], 1)
        self.assertEqual(cp_res["beans"][0]["prefix"], "ecos.webapp.management.sanitizing")

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_get_health_ignores_unknown_components_when_overall_up(self, mock_urlopen):
        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/health"):
                return _FakeResponse({
                    "status": "UP",
                    "components": {
                        "discoveryComposite": {"status": "UNKNOWN"},
                        "db": {"status": "UP"},
                    },
                })
            if url.endswith("/actuator/info"):
                return _FakeResponse({})
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        res = actuator_api.get_health(service="emodel", profile="dev", config_dir=self.config_dir)
        self.assertEqual(res["status"], "UP")
        self.assertEqual(res["unhealthy_components"], [])

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_get_logfile_strips_ansi_before_entry_grouping(self, mock_urlopen):
        ansi_log = (
            "\x1b[2m2026-12-15 11:49:04.030\x1b[0;39m \x1b[33m WARN\x1b[0;39m [main] Svc : First warning\n"
            "\x1b[2m2026-12-15 11:49:04.078\x1b[0;39m \x1b[32m INFO\x1b[0;39m [main] Svc : Normal info\n"
            "\x1b[2m2026-12-15 11:49:05.000\x1b[0;39m \x1b[31mERROR\x1b[0;39m [http] Svc : Failure\n"
            "java.lang.RuntimeException: boom\n"
            "\tat ru.citeck.Foo.bar(Foo.kt:12)\n"
        )

        def fake_open(req, timeout=45):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/logfile"):
                return _FakeResponse(ansi_log, status=206, headers={"Content-Range": "bytes 0-200/201"})
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        res = actuator_api.get_logfile(
            service="emodel", tail_kb=16, grep="WARN|ERROR", profile="dev", config_dir=self.config_dir
        )
        self.assertEqual(res["matched_entries"], 2)
        self.assertNotIn("\x1b[", res["content"])
        self.assertIn("First warning", res["content"])
        self.assertIn("RuntimeException: boom", res["content"])
        self.assertNotIn("Normal info", res["content"])

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_get_logfile_range_and_stacktrace_grep(self, mock_urlopen):
        log_text = (
            "partial truncated head line\n"
            "2026-12-14 10:00:00.000  INFO 1 --- [main] App : Started ok\n"
            "2026-12-14 10:01:00.000 ERROR 1 --- [http-1] Handler : Boom failed\n"
            "java.lang.IllegalStateException: bad state\n"
            "\tat ru.citeck.ecos.Test.run(Test.kt:42)\n"
            "2026-12-14 10:02:00.000  INFO 1 --- [main] App : Recovered\n"
        )
        seen_ranges = []

        def fake_open(req, timeout=45):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/logfile"):
                seen_ranges.append(req.get_header("Range"))
                return _FakeResponse(
                    log_text,
                    status=206,
                    headers={"Content-Range": f"bytes 100-{100 + len(log_text) - 1}/5000"},
                )
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        res = actuator_api.get_logfile(
            service="emodel", tail_kb=32, grep="IllegalStateException", profile="dev", config_dir=self.config_dir
        )
        self.assertEqual(seen_ranges, ["bytes=-32768"])
        self.assertEqual(res["http_status"], 206)
        self.assertEqual(res["total_bytes"], 5000)
        self.assertEqual(res["matched_entries"], 1)
        self.assertIn("Boom failed", res["content"])
        self.assertIn("ru.citeck.ecos.Test.run", res["content"])
        self.assertNotIn("Started ok", res["content"])
        self.assertNotIn("partial truncated", res["content"])

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_get_logfile_404_mentions_admin_logs(self, mock_urlopen):
        def fake_open(req, timeout=45):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/logfile"):
                raise _http_error(url, 404, "Not Found", "")
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        with self.assertRaises(actuator_api.ActuatorNotFoundError) as ctx:
            actuator_api.get_logfile(service="emodel", profile="dev", config_dir=self.config_dir)
        self.assertIn("admin_logs", str(ctx.exception))

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_get_logfile_416_retries_without_range(self, mock_urlopen):
        calls = []

        def fake_open(req, timeout=45):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/logfile"):
                rng = req.get_header("Range")
                calls.append(rng)
                if rng:
                    raise _http_error(url, 416, "Range Not Satisfiable", "")
                return _FakeResponse("2026-12-14 10:00:00.000  INFO 1 --- small file\n", status=200)
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        res = actuator_api.get_logfile(service="emodel", tail_kb=64, profile="dev", config_dir=self.config_dir)
        self.assertEqual(calls, ["bytes=-65536", None])
        self.assertEqual(res["http_status"], 200)
        self.assertIn("small file", res["content"])

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_loggers_get_and_set_all_instances(self, mock_urlopen):
        post_bodies = []

        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/loggers"):
                return _FakeResponse({
                    "levels": ["OFF", "ERROR", "WARN", "INFO", "DEBUG", "TRACE"],
                    "loggers": {
                        "ROOT": {"configuredLevel": "INFO", "effectiveLevel": "INFO"},
                        "ru.citeck.ecos.model": {"configuredLevel": "DEBUG", "effectiveLevel": "DEBUG"},
                        "org.springframework": {"configuredLevel": None, "effectiveLevel": "INFO"},
                    },
                })
            if "/actuator/loggers/ru.citeck.ecos.model" in url:
                if req.get_method() == "POST":
                    post_bodies.append((url, json.loads(req.data.decode("utf-8"))))
                    return _FakeResponse(b"", status=204)
                return _FakeResponse({"configuredLevel": "DEBUG", "effectiveLevel": "DEBUG"})
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        listed = actuator_api.get_loggers(
            service="emodel", only_configured=True, profile="dev", config_dir=self.config_dir
        )
        self.assertEqual(list(listed["loggers"].keys()), ["ROOT", "ru.citeck.ecos.model"])

        updated = actuator_api.set_logger_level(
            service="emodel",
            logger_name="ru.citeck.ecos.model",
            level="debug",
            all_instances=True,
            profile="dev",
            config_dir=self.config_dir,
        )
        self.assertEqual(updated["updated_instances"], 2)
        self.assertEqual(updated["requested_level"], "DEBUG")
        self.assertIn("reminder", updated)
        self.assertEqual(len(post_bodies), 2)
        self.assertEqual(post_bodies[0][1], {"configuredLevel": "DEBUG"})

        reset_res = actuator_api.set_logger_level(
            service="emodel",
            logger_name="ru.citeck.ecos.model",
            level="RESET",
            profile="dev",
            config_dir=self.config_dir,
        )
        self.assertEqual(reset_res["requested_level"], "RESET")
        self.assertNotIn("reminder", reset_res)
        self.assertEqual(post_bodies[-1][1], {"configuredLevel": None})

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_metrics_snapshot_list_and_single(self, mock_urlopen):
        metric_values = {
            "process.uptime": {"measurements": [{"statistic": "VALUE", "value": 3665.0}]},
            "system.cpu.count": {"measurements": [{"statistic": "VALUE", "value": 4.0}]},
            "process.cpu.usage": {"measurements": [{"statistic": "VALUE", "value": 0.125}]},
            "jvm.memory.used": {"measurements": [{"statistic": "VALUE", "value": 512 * 1024 * 1024}]},
            "jvm.memory.max": {"measurements": [{"statistic": "VALUE", "value": 1024 * 1024 * 1024}]},
            "jvm.threads.live": {"measurements": [{"statistic": "VALUE", "value": 85.0}]},
            "hikaricp.connections.active": {"measurements": [{"statistic": "VALUE", "value": 3.0}]},
            "hikaricp.connections.max": {"measurements": [{"statistic": "VALUE", "value": 64.0}]},
            "http.server.requests": {
                "name": "http.server.requests",
                "measurements": [
                    {"statistic": "COUNT", "value": 100.0},
                    {"statistic": "TOTAL_TIME", "value": 5.0},
                    {"statistic": "MAX", "value": 0.25},
                ],
                "availableTags": [{"tag": "uri", "values": ["/api/records/query"]}],
            },
        }

        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/metrics"):
                return _FakeResponse({"names": sorted(metric_values.keys())})
            if "/actuator/metrics/" in url:
                mname = url.split("/actuator/metrics/", 1)[1].split("?", 1)[0]
                return _FakeResponse(metric_values[mname])
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        snap = actuator_api.get_metrics(service="emodel", profile="dev", config_dir=self.config_dir)
        self.assertEqual(snap["mode"], "snapshot")
        self.assertEqual(snap["snapshot"]["uptime_human"], "1h 1m 5s")
        self.assertEqual(snap["snapshot"]["cpu"]["process_pct"], 12.5)
        self.assertEqual(snap["snapshot"]["memory_mb"]["heap_used"], 512.0)
        self.assertEqual(snap["snapshot"]["memory_mb"]["heap_usage_pct"], 50.0)
        self.assertEqual(snap["snapshot"]["db_pool"]["source"], "hikaricp")
        self.assertEqual(snap["snapshot"]["db_pool"]["active"], 3)
        self.assertEqual(snap["snapshot"]["http_server_requests"]["avg_ms"], 50.0)

        listed = actuator_api.get_metrics(service="emodel", search="hikari", profile="dev", config_dir=self.config_dir)
        self.assertEqual(listed["mode"], "list")
        self.assertEqual(listed["names"], ["hikaricp.connections.active", "hikaricp.connections.max"])

        single = actuator_api.get_metrics(
            service="emodel", metric_name="http.server.requests", tag="status:200", profile="dev", config_dir=self.config_dir
        )
        self.assertEqual(single["mode"], "metric")
        self.assertEqual(single["metric"]["name"], "http.server.requests")

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_metrics_snapshot_falls_back_to_jdbc_pool_metrics(self, mock_urlopen):
        metric_values = {
            "process.uptime": {"measurements": [{"statistic": "VALUE", "value": 658.96}]},
            "jdbc.connections.active": {"measurements": [{"statistic": "VALUE", "value": 2.0}]},
            "jdbc.connections.idle": {"measurements": [{"statistic": "VALUE", "value": 8.0}]},
            "jdbc.connections.max": {"measurements": [{"statistic": "VALUE", "value": 64.0}]},
        }

        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/metrics"):
                return _FakeResponse({"names": sorted(metric_values.keys())})
            if "/actuator/metrics/" in url:
                mname = url.split("/actuator/metrics/", 1)[1].split("?", 1)[0]
                return _FakeResponse(metric_values[mname])
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        snap = actuator_api.get_metrics(service="emodel", profile="dev", config_dir=self.config_dir)
        self.assertEqual(snap["snapshot"]["uptime_seconds"], 659.0)
        self.assertEqual(snap["snapshot"]["uptime_human"], "10m 59s")
        self.assertEqual(snap["snapshot"]["db_pool"]["source"], "jdbc")
        self.assertEqual(snap["snapshot"]["db_pool"]["active"], 2)
        self.assertEqual(snap["snapshot"]["db_pool"]["max"], 64)

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_threaddump_detects_deadlock_and_prioritizes_blocked(self, mock_urlopen):
        dump = {
            "threads": [
                {
                    "threadId": 10,
                    "threadName": "worker-1",
                    "threadState": "BLOCKED",
                    "lockName": "java.lang.Object@1",
                    "lockOwnerId": 20,
                    "lockOwnerName": "worker-2",
                    "stackTrace": [{"className": "ru.citeck.ecos.A", "methodName": "lockB", "fileName": "A.kt", "lineNumber": 10}],
                },
                {
                    "threadId": 20,
                    "threadName": "worker-2",
                    "threadState": "BLOCKED",
                    "lockName": "java.lang.Object@2",
                    "lockOwnerId": 10,
                    "lockOwnerName": "worker-1",
                    "stackTrace": [{"className": "ru.citeck.ecos.B", "methodName": "lockA", "fileName": "B.kt", "lineNumber": 20}],
                },
                {
                    "threadId": 30,
                    "threadName": "idle-pool",
                    "threadState": "WAITING",
                    "stackTrace": [],
                },
            ]
        }

        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            if url.endswith("/actuator/threaddump"):
                return _FakeResponse(dump)
            raise AssertionError(f"Unexpected URL: {url}")

        mock_urlopen.side_effect = fake_open
        res = actuator_api.get_threaddump(service="emodel", profile="dev", config_dir=self.config_dir)
        self.assertEqual(res["total_threads"], 3)
        self.assertEqual(res["blocked_count"], 2)
        self.assertEqual(len(res["deadlock_cycles"]), 1)
        self.assertEqual(res["threads"][0]["state"], "BLOCKED")
        self.assertIn("ru.citeck.ecos.A.lockB(A.kt:10)", res["threads"][0]["stack_trace"])

    @patch("lib.actuator_api.urllib.request.urlopen")
    def test_inspect_endpoints(self, mock_urlopen):
        payloads = {
            "caches": {"cacheManagers": {"mgr": {"caches": {"recordsCache": {"target": "Caffeine"}, "other": {"target": "Map"}}}}},
            "scheduledtasks": {"cron": [{"runnable": {"target": "ru.citeck.Job.run"}, "expression": "0 * * * * *"}]},
            "mappings": {
                "contexts": {
                    "app": {
                        "mappings": {
                            "dispatcherServlets": {
                                "dispatcherServlet": [
                                    {
                                        "handler": "RecordsCtrl#query",
                                        "predicate": "{POST [/api/records/query]}",
                                        "details": {"requestMappingConditions": {"methods": ["POST"], "patterns": ["/api/records/query"]}},
                                    }
                                ]
                            }
                        }
                    }
                }
            },
            "conditions": {
                "contexts": {
                    "app": {
                        "positiveMatches": {"EcosActuatorSanitizingAutoConfiguration": [{"condition": "OnClass"}]},
                        "negativeMatches": {"OtherAutoConfig": {"notMatched": [{"message": "missing bean"}]}},
                    }
                }
            },
        }

        def fake_open(req, timeout=30):
            url = req.full_url
            if url.endswith("/admin/applications"):
                return _FakeResponse(SBA_APPS_FIXTURE)
            ep = url.rsplit("/", 1)[-1]
            return _FakeResponse(payloads[ep])

        mock_urlopen.side_effect = fake_open
        caches = actuator_api.inspect_endpoint(service="emodel", endpoint="caches", search="records", profile="dev", config_dir=self.config_dir)
        self.assertEqual(caches["total"], 1)
        self.assertEqual(caches["caches"][0]["name"], "recordsCache")

        tasks = actuator_api.inspect_endpoint(service="emodel", endpoint="scheduledtasks", profile="dev", config_dir=self.config_dir)
        self.assertEqual(tasks["total"], 1)
        self.assertEqual(tasks["tasks"][0]["expression"], "0 * * * * *")

        mappings = actuator_api.inspect_endpoint(service="emodel", endpoint="mappings", search="/api/records", profile="dev", config_dir=self.config_dir)
        self.assertEqual(mappings["total"], 1)

        conds = actuator_api.inspect_endpoint(service="emodel", endpoint="conditions", search="Sanitizing", profile="dev", config_dir=self.config_dir)
        self.assertEqual(conds["positive_total"], 1)
        self.assertEqual(conds["negative_total"], 0)

    def test_validation_and_server_guard(self):
        with self.assertRaises(ValueError):
            actuator_api.get_health(service="../etc/passwd", profile="dev", config_dir=self.config_dir)
        with self.assertRaises(ValueError):
            actuator_api.set_logger_level(service="emodel", logger_name="ROOT", level="INVALID", profile="dev", config_dir=self.config_dir)
        with self.assertRaises(ValueError):
            actuator_api.inspect_endpoint(service="emodel", endpoint="shutdown", profile="dev", config_dir=self.config_dir)

        with patch.dict(os.environ, {"CITECK_ALLOWED_SERVERS": "http://localhost"}):
            with self.assertRaises(actuator_api.ActuatorApiError) as ctx:
                actuator_api.list_applications(profile="dev", config_dir=self.config_dir)
            self.assertIn("CITECK_ALLOWED_SERVERS", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
