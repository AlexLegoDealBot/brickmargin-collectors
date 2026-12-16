"""
Offline test of who gets an alert email and at what threshold (send_alerts.py).
No database, nothing sent. Run from the repo root:

    python3 tests/test_alert_rules.py
"""
import ast, os, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
src = open(os.path.join(ROOT, "send_alerts.py")).read()
ns = {}
for node in ast.parse(src).body:   # load the four rule functions without the script's network set-up
    if isinstance(node, ast.FunctionDef) and node.name in ("default_is_off", "has_own_rule", "move_threshold", "watch_is_quiet"):
        exec(compile(ast.Module([node], []), "send_alerts", "exec"), ns)
quiet, threshold = ns["watch_is_quiet"], ns["move_threshold"]

ON = {"email_opt_in": True, "notify_all": True}
def watch(**k): return {"notify_email": True, "target_drop_pct": None, "target_price": None, **k}


class AlertRules(unittest.TestCase):
    def test_zero_default_no_rule_is_quiet(self):
        for zero in (0, 0.0, "0"):
            self.assertTrue(quiet(watch(), {**ON, "alert_drop_pct": zero}))

    def test_zero_default_with_explicit_percentage(self):
        w = watch(target_drop_pct=10)
        self.assertFalse(quiet(w, {**ON, "alert_drop_pct": 0}))
        self.assertEqual(threshold(w, {**ON, "alert_drop_pct": 0}), 10.0)

    def test_zero_default_with_dollar_target(self):
        w = watch(target_price=400)
        self.assertFalse(quiet(w, {**ON, "alert_drop_pct": 0}))        # the target alert still stands
        self.assertEqual(threshold(w, {**ON, "alert_drop_pct": 0}), 0.0)   # and no value-move alerts are added

    def test_dollar_target_under_a_nonzero_default_still_gets_move_alerts(self):
        self.assertEqual(threshold(watch(target_price=400), {**ON, "alert_drop_pct": 8}), 8.0)

    def test_muted_set_is_quiet_whatever_the_default(self):
        for default in (0, 5, None):
            self.assertTrue(quiet(watch(notify_email=False, target_drop_pct=10), {**ON, "alert_drop_pct": default}))

    def test_missing_default_is_not_zero(self):
        self.assertFalse(quiet(watch(), {**ON, "alert_drop_pct": None}))
        self.assertFalse(quiet(watch(), dict(ON)))
        self.assertEqual(threshold(watch(), {**ON, "alert_drop_pct": None}), 5.0)

    def test_master_switch_and_consent(self):
        self.assertTrue(quiet(watch(target_drop_pct=10), {"email_opt_in": True, "notify_all": False, "alert_drop_pct": 5}))
        self.assertTrue(quiet(watch(target_drop_pct=10), {"email_opt_in": False, "notify_all": True, "alert_drop_pct": 5}))

    def test_weekly_digest_does_not_read_alert_rules(self):
        digest = open(os.path.join(ROOT, "send_digest.py")).read()
        for field in ("alert_drop_pct", "target_drop_pct", "target_price", "notify_email"):
            self.assertNotIn(field, digest)        # the digest lists every watched set; these rules never reach it
        self.assertIn("notify_all", digest); self.assertIn("email_opt_in", digest)   # it honours the master switch and consent


if __name__ == "__main__":
    unittest.main(verbosity=1)
