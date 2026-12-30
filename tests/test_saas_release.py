"""Live legacy workers must share the old ledger until the last primary is stopped."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.saas.release import use_pinned_sender


class RolloutTests(unittest.TestCase):
    def test_pin_only_the_live_cloud_runner(self):
        args = SimpleNamespace(db=None, dry_run=False)
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(use_pinned_sender(args, None))
            os.environ.update(SUPABASE_URL="https://example.invalid", SUPABASE_SERVICE_KEY="fixture")
            self.assertTrue(use_pinned_sender(args, None))
            args.dry_run = True
            self.assertFalse(use_pinned_sender(args, None))
            args.dry_run = False
            args.db = "explicit.db"
            self.assertFalse(use_pinned_sender(args, None))
