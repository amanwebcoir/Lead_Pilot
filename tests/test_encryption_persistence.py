"""
Tests for encryption key persistence and credential decryption.

This test suite validates:
1. Encryption key validation on startup
2. Persistent key across restarts
3. Credential decryption consistency
4. Error handling for missing/invalid keys
5. Graceful degradation when keys cannot be decrypted
"""

import os
import unittest
from unittest.mock import patch, MagicMock

from cryptography.fernet import Fernet


class TestEncryptionKeyValidation(unittest.TestCase):
    """Test encryption key validation."""

    def setUp(self):
        """Reset encryption state before each test."""
        from backend.core import security
        security.reset_encryption_validation()

    def tearDown(self):
        """Clean up after each test."""
        from backend.core import security
        security.reset_encryption_validation()

    def test_encryption_key_required_on_startup(self):
        """Test that encryption key is required on startup."""
        from backend.core.security import validate_encryption_on_startup, EncryptionKeyError
        
        # Temporarily unset the key
        with patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": ""}):
            self.setUp()  # Reset validation
            is_valid, error_msg = validate_encryption_on_startup()
            self.assertFalse(is_valid)
            self.assertIn("LEADPILOT_ENCRYPTION_KEY not set", error_msg)

    def test_encryption_key_invalid_format(self):
        """Test that invalid key format is rejected."""
        from backend.core.security import validate_encryption_on_startup
        
        with patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": "invalid_key"}):
            self.setUp()  # Reset validation
            is_valid, error_msg = validate_encryption_on_startup()
            self.assertFalse(is_valid)
            self.assertIn("invalid", error_msg.lower())

    def test_valid_encryption_key_accepted(self):
        """Test that a valid Fernet key is accepted."""
        from backend.core.security import validate_encryption_on_startup
        
        # Generate a valid key
        valid_key = Fernet.generate_key().decode()
        
        with patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": valid_key}):
            self.setUp()  # Reset validation
            is_valid, error_msg = validate_encryption_on_startup()
            self.assertTrue(is_valid)
            self.assertEqual(error_msg, "")

    def test_no_temporary_key_generation(self):
        """Test that temporary keys are NOT generated on startup."""
        from backend.core.security import validate_encryption_on_startup, _get_fernet
        
        # With missing key, validation should fail (not silently generate)
        with patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": ""}):
            self.setUp()  # Reset validation
            is_valid, error_msg = validate_encryption_on_startup()
            self.assertFalse(is_valid)
            
            # Attempting to use _get_fernet should raise, not generate
            with self.assertRaises(Exception):
                _get_fernet()


class TestCredentialEncryption(unittest.TestCase):
    """Test credential encryption and decryption."""

    def setUp(self):
        """Set up a valid encryption key for testing."""
        from backend.core import security
        security.reset_encryption_validation()
        
        self.valid_key = Fernet.generate_key().decode()
        self.patcher = patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": self.valid_key})
        self.patcher.start()

    def tearDown(self):
        """Clean up."""
        self.patcher.stop()
        from backend.core import security
        security.reset_encryption_validation()

    def test_encrypt_decrypt_roundtrip(self):
        """Test that encryption and decryption are symmetric."""
        from backend.core.security import encrypt_key, decrypt_key
        
        plaintext = "sk-test-secret-key-1234"
        encrypted = encrypt_key(plaintext)
        
        # Encrypted should be different from plaintext
        self.assertNotEqual(encrypted, plaintext)
        
        # Decrypted should match original
        decrypted = decrypt_key(encrypted)
        self.assertEqual(decrypted, plaintext)

    def test_empty_string_handling(self):
        """Test that empty strings are handled correctly."""
        from backend.core.security import encrypt_key, decrypt_key
        
        self.assertEqual(encrypt_key(""), "")
        self.assertEqual(decrypt_key(""), "")

    def test_special_characters_in_plaintext(self):
        """Test encryption/decryption with special characters."""
        from backend.core.security import encrypt_key, decrypt_key
        
        plaintexts = [
            "password!@#$%^&*()",
            "API_key/with+special=chars",
            "Unicode: 🔐🔑",
            "Very long password " * 10,
        ]
        
        for plaintext in plaintexts:
            with self.subTest(plaintext=plaintext[:20]):
                encrypted = encrypt_key(plaintext)
                decrypted = decrypt_key(encrypted)
                self.assertEqual(decrypted, plaintext)

    def test_different_keys_cannot_decrypt(self):
        """Test that credentials encrypted with one key cannot be decrypted with another."""
        from backend.core.security import encrypt_key, decrypt_key
        
        plaintext = "secret"
        encrypted = encrypt_key(plaintext)
        
        # Create a different key
        different_key = Fernet.generate_key().decode()
        
        # Patch with different key
        with patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": different_key}):
            from backend.core import security
            security.reset_encryption_validation()
            
            # Decryption should fail gracefully (return empty string, not crash)
            decrypted = decrypt_key(encrypted)
            self.assertEqual(decrypted, "")


class TestDecryptionErrorHandling(unittest.TestCase):
    """Test error handling during decryption."""

    def setUp(self):
        """Set up a valid encryption key for testing."""
        from backend.core import security
        security.reset_encryption_validation()
        
        self.valid_key = Fernet.generate_key().decode()
        self.patcher = patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": self.valid_key})
        self.patcher.start()

    def tearDown(self):
        """Clean up."""
        self.patcher.stop()
        from backend.core import security
        security.reset_encryption_validation()

    def test_invalid_token_handled_gracefully(self):
        """Test that invalid tokens don't crash decryption."""
        from backend.core.security import decrypt_key
        
        invalid_tokens = [
            "not-a-valid-token",
            "gAAAAABo5XxY",  # Too short
            "gAAAAABo5Xxx" * 10,  # Corrupted
        ]
        
        for token in invalid_tokens:
            with self.subTest(token=token[:20]):
                # Should return empty string, not raise
                result = decrypt_key(token)
                self.assertEqual(result, "")

    def test_no_plaintext_in_logs(self):
        """Test that decryption errors don't log plaintext."""
        from backend.core.security import decrypt_key
        
        with patch("backend.core.security.logger") as mock_logger:
            decrypt_key("invalid_token")
            
            # Check that logger was called but no plaintext exposed
            if mock_logger.warning.called:
                for call in mock_logger.warning.call_args_list:
                    # Ensure plaintext not in log messages
                    args_str = str(call)
                    self.assertNotIn("sk-", args_str)  # API key prefix
                    self.assertNotIn("gsk_", args_str)  # Groq key prefix


class TestPersistenceAcrossRestarts(unittest.TestCase):
    """Test that credentials persist correctly across app restarts."""

    def setUp(self):
        """Set up a valid encryption key for testing."""
        from backend.core import security
        security.reset_encryption_validation()
        
        self.valid_key = Fernet.generate_key().decode()
        self.patcher = patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": self.valid_key})
        self.patcher.start()

    def tearDown(self):
        """Clean up."""
        self.patcher.stop()
        from backend.core import security
        security.reset_encryption_validation()

    def test_same_key_decrypts_all_credentials(self):
        """Test that the same key can decrypt multiple credentials."""
        from backend.core.security import encrypt_key, decrypt_key
        
        credentials = {
            "smtp_password": "password123",
            "api_key_groq": "gsk_1234567890abcdef",
            "api_key_openrouter": "sk-or-v1-abcdef123456",
        }
        
        # Encrypt all with same key
        encrypted_credentials = {
            name: encrypt_key(plaintext)
            for name, plaintext in credentials.items()
        }
        
        # Simulate app restart by resetting validation
        from backend.core import security
        security.reset_encryption_validation()
        
        # Decrypt all with same key (simulating restart)
        decrypted_credentials = {
            name: decrypt_key(encrypted)
            for name, encrypted in encrypted_credentials.items()
        }
        
        # All should match original
        self.assertEqual(decrypted_credentials, credentials)

    def test_key_mismatch_after_restart_handled_gracefully(self):
        """Test that key mismatch after restart is handled gracefully."""
        from backend.core.security import encrypt_key, decrypt_key
        
        plaintext = "secret"
        encrypted = encrypt_key(plaintext)
        
        # Simulate restart with different key
        different_key = Fernet.generate_key().decode()
        with patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": different_key}):
            from backend.core import security
            security.reset_encryption_validation()
            
            # Decryption should fail gracefully
            decrypted = decrypt_key(encrypted)
            self.assertEqual(decrypted, "")
            
            # UI should be able to show warning to user
            # (instead of crashing)


class TestMaskingFunction(unittest.TestCase):
    """Test the masking function for safe display."""

    def test_mask_short_strings(self):
        """Test masking of short strings."""
        from backend.core.security import mask_key
        
        self.assertEqual(mask_key(""), "")
        self.assertEqual(mask_key("1234"), "****")
        self.assertEqual(mask_key("12345678"), "****")  # Exactly 8 chars

    def test_mask_long_strings(self):
        """Test masking of long strings."""
        from backend.core.security import mask_key
        
        plaintext = "sk-org-1234567890abcdefghij"
        masked = mask_key(plaintext)
        
        # Should show first 4 and last 4
        self.assertEqual(masked, "sk-o...ghij")
        self.assertEqual(len(masked), 11)  # "sk-o" + "..." + "ghij"


class TestEncryptionWithSMTPAccounts(unittest.TestCase):
    """Test encryption with actual SMTP account passwords."""

    def setUp(self):
        """Set up a valid encryption key for testing."""
        from backend.core import security
        security.reset_encryption_validation()
        
        self.valid_key = Fernet.generate_key().decode()
        self.patcher = patch.dict(os.environ, {"LEADPILOT_ENCRYPTION_KEY": self.valid_key})
        self.patcher.start()

    def tearDown(self):
        """Clean up."""
        self.patcher.stop()
        from backend.core import security
        security.reset_encryption_validation()

    def test_smtp_password_encryption(self):
        """Test that SMTP passwords encrypt/decrypt correctly."""
        from backend.core.security import encrypt_key, decrypt_key
        
        smtp_passwords = [
            "gmail_app_password_16chars",
            "sendgrid_api_key_abcd1234",
            "aws_ses_smtp_password",
        ]
        
        for password in smtp_passwords:
            with self.subTest(password=password[:10]):
                encrypted = encrypt_key(password)
                decrypted = decrypt_key(encrypted)
                self.assertEqual(decrypted, password)


if __name__ == "__main__":
    unittest.main()
