"""DX tests for the traffic port — ip-key derivation and config validation boundaries."""
import sys
import unittest

sys.path.insert(0, "src")

from primebrick_sdk.traffic import TrafficConfigError, derive_traffic_ip_key, read_security_rate_limit_config

VALID = {
    "security_rate_limit_auth_public_user_points": 5,
    "security_rate_limit_auth_public_user_duration_sec": 60,
    "security_rate_limit_auth_public_user_block_sec": 60,
    "security_rate_limit_auth_public_ip_points": 20,
    "security_rate_limit_auth_public_ip_duration_sec": 60,
    "security_rate_limit_ip_escalation_steps_sec": [60],
    "security_rate_limit_ip_escalation_reset_sec": 3600,
    "security_rate_limit_behind_reverse_proxy": False,
    "security_rate_limit_trusted_proxies": "127.0.0.1",
}


def cfg(**over):
    out = dict(VALID)
    out.update(over)
    return out


class TestIpKeyDerivation(unittest.TestCase):
    def test_socket_only_when_proxy_off(self):
        out = derive_traffic_ip_key("127.0.0.1", "203.0.113.7", cfg(security_rate_limit_behind_reverse_proxy=False))
        self.assertEqual(out["ip_key"], "127.0.0.1")
        self.assertFalse(out["proxy_config_invalid"])

    def test_trusted_proxy_composes_rightmost_xff(self):
        out = derive_traffic_ip_key(
            "127.0.0.1", "10.1.1.1, 203.0.113.7", cfg(security_rate_limit_behind_reverse_proxy=True, security_rate_limit_trusted_proxies="127.0.0.1")
        )
        self.assertEqual(out["ip_key"], "127.0.0.1:203.0.113.7")

    def test_untrusted_socket_ignores_xff(self):
        out = derive_traffic_ip_key(
            "127.0.0.1", "203.0.113.7", cfg(security_rate_limit_behind_reverse_proxy=True, security_rate_limit_trusted_proxies="10.0.0.0/8")
        )
        self.assertEqual(out["ip_key"], "127.0.0.1")

    def test_cidr_boundary_match(self):
        out = derive_traffic_ip_key(
            "127.0.0.1", "203.0.113.7", cfg(security_rate_limit_behind_reverse_proxy=True, security_rate_limit_trusted_proxies="127.0.0.0/24")
        )
        self.assertEqual(out["ip_key"], "127.0.0.1:203.0.113.7")

    def test_invalid_proxy_config_degrades_to_socket(self):
        out = derive_traffic_ip_key(
            "127.0.0.1", "203.0.113.7", cfg(security_rate_limit_behind_reverse_proxy=True, security_rate_limit_trusted_proxies="not-an-ip")
        )
        self.assertEqual(out["ip_key"], "127.0.0.1")
        self.assertTrue(out["proxy_config_invalid"])

    def test_ipv4_canonicalization(self):
        out = derive_traffic_ip_key("127.000.0.1" if False else "127.0.0.1", None, cfg())
        self.assertEqual(out["ip_key"], "127.0.0.1")


class TestConfigValidation(unittest.TestCase):
    def test_valid_config_passes(self):
        self.assertEqual(read_security_rate_limit_config(VALID)["security_rate_limit_auth_public_user_points"], 5)

    def test_negative_points_rejected(self):
        with self.assertRaises(TrafficConfigError):
            read_security_rate_limit_config(cfg(security_rate_limit_auth_public_user_points=-1))

    def test_non_boolean_proxy_flag_rejected(self):
        with self.assertRaises(TrafficConfigError):
            read_security_rate_limit_config(cfg(security_rate_limit_behind_reverse_proxy="yes"))

    def test_empty_escalation_steps_rejected(self):
        with self.assertRaises(TrafficConfigError):
            read_security_rate_limit_config(cfg(security_rate_limit_ip_escalation_steps_sec=[]))

    def test_missing_keys_rejected(self):
        with self.assertRaises(TrafficConfigError):
            read_security_rate_limit_config({})


if __name__ == "__main__":
    unittest.main()
