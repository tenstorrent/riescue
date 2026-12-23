# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0
#
import unittest

from tests.cli_tests.riescuec.base import BaseRiescueCTest


class ZicondTest(BaseRiescueCTest):
    "Runs ZICOND test plan"

    def test_cli(self):
        cli_args = ["--test_priv_mode", "machine", "--cpuconfig", "dtest_framework/lib/config_scalar_crypto.json", "--whisper_config_json", "dtest_framework/lib/whisper_config_scalar_crypto.json"]
        self.run_tp_mode(plan="zkt", cli_args=cli_args)


if __name__ == "__main__":
    unittest.main(verbosity=2)
