"""Unit tests for the in-game & network performance comparator (verification/perf/compare.py)."""
from __future__ import annotations

import argparse
import unittest

from verification.perf import compare, server_harness


class CompareMetricsTests(unittest.TestCase):
    def test_lower_is_better_improvement_and_50pct_target(self):
        base = {
            "steady": {
                "sc": {"jitter_ms": 4.0, "p95_ms": 20.0, "p99_ms": 30.0, "max_ms": 40.0,
                       "coalesced_pct": 20.0, "kbps": 40.0, "hz": 80.0},
                "cs": {"hz": 80.0, "p95_ms": 16.0},
                "fps": {"avg": 60.0, "p95_ms": 18.0, "p99_ms": 24.0, "max_ms": 40.0},
                "long_tasks": {"count": 4, "total_ms": 240.0},
                "lobby_polls_in_game": 20,
            },
            "app_rtt_ms": {"p50": 60.0, "p95": 80.0, "max": 100.0},
            "input_to_ws_ms": {"p50": 10.0, "p95": 18.0},
        }
        cand = {
            "steady": {
                "sc": {"jitter_ms": 1.6, "p95_ms": 10.0, "p99_ms": 12.0, "max_ms": 18.0,
                       "coalesced_pct": 8.0, "kbps": 18.0, "hz": 60.0},
                "cs": {"hz": 60.0, "p95_ms": 16.0},
                "fps": {"avg": 120.0, "p95_ms": 8.5, "p99_ms": 10.0, "max_ms": 15.0},
                "long_tasks": {"count": 0, "total_ms": 0.0},
                "lobby_polls_in_game": 0,
            },
            "app_rtt_ms": {"p50": 35.0, "p95": 40.0, "max": 48.0},
            "input_to_ws_ms": {"p50": 4.0, "p95": 8.0},
        }
        rows = {r["metric"]: r for r in compare.compare_runs(base, cand)}
        self.assertAlmostEqual(rows["sc_jitter_ms"]["improvement_pct"], 60.0, places=1)
        self.assertTrue(rows["sc_jitter_ms"]["meets_50pct"])
        self.assertAlmostEqual(rows["sc_p95_ms"]["improvement_pct"], 50.0, places=1)
        self.assertTrue(rows["sc_p95_ms"]["meets_50pct"])
        self.assertAlmostEqual(rows["app_rtt_p95_ms"]["improvement_pct"], 50.0, places=1)
        self.assertTrue(rows["app_rtt_p95_ms"]["meets_50pct"])
        self.assertAlmostEqual(rows["fps_avg"]["improvement_pct"], 100.0, places=1)
        self.assertTrue(rows["fps_avg"]["meets_50pct"])
        self.assertAlmostEqual(rows["long_tasks_count"]["improvement_pct"], 100.0, places=1)
        self.assertAlmostEqual(rows["lobby_polls_in_game"]["improvement_pct"], 100.0, places=1)

    def test_regressions_are_negative_and_never_meet_target(self):
        base = {"app_rtt_ms": {"p50": 40.0, "p95": 50.0}}
        cand = {"app_rtt_ms": {"p50": 60.0, "p95": 75.0}}
        rows = {r["metric"]: r for r in compare.compare_runs(base, cand)}
        self.assertAlmostEqual(rows["app_rtt_p50_ms"]["improvement_pct"], -50.0, places=1)
        self.assertFalse(rows["app_rtt_p50_ms"]["meets_50pct"])

    def test_zero_baseline_and_missing_fields_do_not_divide_by_zero(self):
        base = {"steady": {"long_tasks": {"count": 0, "total_ms": 0.0}}}
        cand = {"steady": {"long_tasks": {"count": 0, "total_ms": 0.0}}}
        rows = {r["metric"]: r for r in compare.compare_runs(base, cand)}
        self.assertEqual(rows["long_tasks_count"]["improvement_pct"], 0.0)
        self.assertFalse(rows["long_tasks_count"]["meets_50pct"])
        self.assertNotIn("app_rtt_p50_ms", rows)

    def test_parse_ss_ti_extracts_tcp_kernel_metrics(self):
        sample = (
            "State Recv-Q Send-Q Local Address:Port Peer Address:Port\n"
            "ESTAB 0 0 192.168.1.20:18680 192.168.1.50:54321\n"
            "\t cubic wscale:8,7 rto:236 rtt:32.4/1.8 ato:40 mss:1228 pmtu:1280 "
            "cwnd:10 bytes_acked:759801 retrans:0/2 lost:1 pacing_rate 4.5Mbps nodelay\n"
        )
        parsed = compare.parse_ss_ti(sample, port=18680)
        self.assertEqual(len(parsed), 1)
        conn = parsed[0]
        self.assertAlmostEqual(conn["rtt_ms"], 32.4)
        self.assertAlmostEqual(conn["rttvar_ms"], 1.8)
        self.assertEqual(conn["cwnd"], 10)
        self.assertEqual(conn["retrans_total"], 2)
        self.assertEqual(conn["lost"], 1)
        self.assertEqual(conn["mss"], 1228)
        self.assertTrue(conn["nodelay"])
        self.assertEqual(conn["cc"], "cubic")


class ServerHarnessTests(unittest.TestCase):
    def test_only_harness_owned_containers_can_be_replaced_or_stopped(self):
        self.assertEqual(server_harness.container_name("nzp-perf-bench"), "nzp-perf-bench")
        for name in ("nzp-coop", "nzp", "nzp-perf-", "nzp-perf-a;b", ""):
            with self.assertRaises(argparse.ArgumentTypeError):
                server_harness.container_name(name)


if __name__ == "__main__":
    unittest.main()
